"""Kitchen E2E harness for K2 (GitHub issue #28; tech-design 8.2, "E2E harness"): helpers.

Fixtures are in conftest.py. Run:
`LADLE_E2E_BROWSER=<chrome or chromium executable> pytest acceptance/e2e -q`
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

import datetime as dt
import importlib.util
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
WORLD_FILE = REPO_ROOT / "acceptance" / "fixtures" / "k2" / "world.py"
BROWSER_ENV = "LADLE_E2E_BROWSER"
LOCAL_HOSTS = {"localhost", "127.0.0.1"}
RENDER_TIMEOUT_MS = 15_000


def _load_world() -> ModuleType:
    spec = importlib.util.spec_from_file_location("k2_world", WORLD_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("k2_world", module)
    spec.loader.exec_module(module)
    return module


WORLD = _load_world()


@dataclass
class Server:
    port: int
    secret: str = field(repr=False)  # made at runtime; kept out of failure output
    db_path: Path
    media: Path
    world: Any = field(repr=False)
    log: Path

    @property
    def base(self) -> str:
        return f"http://localhost:{self.port}"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def _wait_up(port: int, proc: subprocess.Popen[bytes], log: Path) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            pytest.fail(
                f"K2 E2E: the app exited ({proc.returncode}) before answering; log tail:\n"
                f"{log.read_text(errors='replace')[-1500:]}"
            )
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2):  # noqa: S310
                return
        except urllib.error.HTTPError:
            return  # any HTTP answer (A6 may give 503) means the app is up
        except OSError:
            time.sleep(0.2)
    pytest.fail("K2 E2E: the app did not answer /healthz within 30 s")


@dataclass
class Kitchen:
    """One paired browser context (one kitchen device) against the session's server."""

    server: Server
    context: Any
    blocked: list[str] = field(default_factory=list)
    failed_week_fetches: list[str] = field(default_factory=list)
    _offline: bool = False

    def page_at(self, when: dt.datetime, path: str = "/kitchen") -> Any:
        """A new page whose device clock starts at `when` (ticking), loaded at `path`."""
        page = self.context.new_page()
        page.clock.install(time=when)
        page.goto(self.server.base + path)
        return page

    def pair_at(self, when: dt.datetime) -> Any:
        """Pair this device (GET /k/<secret> -> 303 -> /kitchen) with the clock at `when`."""
        page = self.page_at(when, f"/k/{self.server.secret}")
        assert urlsplit(page.url).path == "/kitchen", (
            f"K2 E2E: pairing ended on {urlsplit(page.url).path}, expected /kitchen"
        )
        return page

    def go_offline(self) -> None:
        """Make every week.json fetch fail from now on (the page itself still loads)."""
        self._offline = True


# --- page reading helpers (the element contract in tech-design 8.2) -----------------------


def wait_rendered(page: Any, date: str, slot: str) -> None:
    """Wait until #today shows `date` and `slot` (the page renders from cache or a fetch)."""
    try:
        page.wait_for_function(
            """([date, slot]) => {
                const t = document.querySelector('#today');
                return !!t && t.dataset.date === date && t.dataset.slot === slot;
            }""",
            arg=[date, slot],
            timeout=RENDER_TIMEOUT_MS,
        )
    except Exception as exc:  # noqa: BLE001 - report what the page shows instead
        pytest.fail(
            f"K2 E2E: #today never showed {date} {slot}; page shows {snapshot(page)!r} "
            f"({exc.__class__.__name__})"
        )


def wait_for(page: Any, script: str, arg: Any, what: str) -> None:
    try:
        page.wait_for_function(script, arg=arg, timeout=RENDER_TIMEOUT_MS)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"K2 E2E: {what}; page shows {snapshot(page)!r} ({exc.__class__.__name__})")


def snapshot(page: Any) -> dict[str, Any]:
    """What the kitchen shows, read from the element contract."""
    result: dict[str, Any] = page.evaluate(
        """() => {
            const q = (s) => document.querySelector(s);
            const today = q('#today');
            const message = q('#message');
            const dot = q('#status-dot');
            const dishes = [...document.querySelectorAll('#dishes .dish')].map((d) => {
                const name = d.querySelector('.dish-name');
                const img = d.querySelector('img');
                const play = d.querySelector('button.play');
                return {
                    id: d.dataset.dishId === undefined ? null : Number(d.dataset.dishId),
                    photo_attr: d.dataset.photo ?? null,
                    name: name ? name.textContent.trim() : null,
                    name_lang: name ? name.getAttribute('lang') : null,
                    name_large: name ? name.classList.contains('large') : false,
                    img: img ? {
                        cls: img.classList.contains('dish-photo'),
                        complete: img.complete,
                        width: img.naturalWidth,
                    } : null,
                    play: play ? Number(play.dataset.dishId) : null,
                    play_visible: play ? play.getClientRects().length > 0 : false,
                };
            });
            return {
                date: today ? today.dataset.date ?? null : null,
                slot: today ? today.dataset.slot ?? null : null,
                slot_label: q('#slot-label') ? q('#slot-label').textContent.trim() : null,
                date_label: q('#date-label') ? q('#date-label').textContent.trim() : null,
                message: message ? message.textContent.trim() : null,
                message_hidden: message
                    ? (message.hidden || message.getClientRects().length === 0) : null,
                dishes,
                dot: dot ? dot.dataset.state ?? null : null,
                dot_visible: dot ? dot.getClientRects().length > 0
                    && getComputedStyle(dot).visibility !== 'hidden' : false,
                all_imgs: [...document.querySelectorAll('img')].map((i) => ({
                    complete: i.complete, width: i.naturalWidth,
                })),
            };
        }"""
    )
    return result

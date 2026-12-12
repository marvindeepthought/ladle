"""D1 Kitchen day, browser half (GitHub issue #46; prd 13; tech-design 6.10 "Kitchen page").

Pass line parts a browser can check: right slot at 14:59 and 15:00 on the fake clock, the
Sunday message, no blank screen, and a DRY RUN label so the screen can't be taken for a live
one. Contract: `GET /kitchen` writes the offset in ms into `<meta name="ladle-clock-offset">`;
the page adds it to the device clock when it picks the date and slot (8.3 "Which slot") and,
with a non-zero offset, shows `#dry-run` (hidden otherwise). The offset is read at page load,
so after a clock step the page is reloaded (the runbook's step too).

Setup: its own app (uvicorn subprocess) with LADLE_DRY_RUN=1 on a temp database holding K2's
synthetic week (`acceptance/fixtures/k2/world.py`) seeded around a fake Monday at least five
weeks ahead, the fake clock set with `python -m app.dryrun clock set`. The device clock is
the real one (Playwright does not fake it), so only the offset can put the page on the fake
date: a page that ignores the meta shows the real date and fails. Run with the kitchen E2E
command (CLAUDE.md); a plain `pytest` skips this folder.
"""

from __future__ import annotations

import importlib.util
import secrets
import subprocess
import sys
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import pytest
from kitchen_e2e import (
    LOCAL_HOSTS,
    REPO_ROOT,
    WORLD,
    _free_port,
    _wait_up,
    snapshot,
    wait_for,
    wait_rendered,
)

KIT_FILE = REPO_ROOT / "acceptance" / "fixtures" / "d" / "kit.py"


def _load_kit() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ladle_dryrun_kit", KIT_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("ladle_dryrun_kit", module)
    spec.loader.exec_module(module)
    return module


K = _load_kit()
SEED_TODAY = K.base_sunday() + timedelta(days=1)  # a Monday: cook_day Tue, sunday after it


@pytest.fixture
def dry_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, Any, str]]:
    with K.make_kit("D1 E2E", tmp_path, monkeypatch) as kit:
        kit.media.mkdir(exist_ok=True)
        world = WORLD.seed(kit.db_path, kit.media, today=SEED_TODAY)
        kit.set_clock(WORLD.ist_instant(world.cook_day, 10, 0))
        secret = secrets.token_hex(32)
        port = _free_port()
        log = tmp_path / "app.log"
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
                env=kit.env(extra={"KITCHEN_SECRET": secret}),
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
        try:
            _wait_up(port, proc, log)
            yield kit, world, f"http://localhost:{port}/k/{secret}"
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        assert kit.recorder.connections == 0, "D1 E2E: the app tried to reach a remote host"


def _dry_run_label(page: Any) -> tuple[bool, str]:
    result: tuple[bool, str] = page.evaluate(
        """() => {
            const el = document.querySelector('#dry-run');
            if (!el) return [false, ''];
            const style = getComputedStyle(el);
            const shown = !el.hidden && style.display !== 'none'
                && style.visibility !== 'hidden' && el.getClientRects().length > 0;
            return [shown, el.textContent.trim()];
        }"""
    )
    return result


def test_D1_e2e_fake_clock_drives_the_slot_and_the_label(
    dry_app: tuple[Any, Any, str], browser: Any
) -> None:
    kit, world, pair_url = dry_app
    context = browser.new_context(timezone_id="Asia/Kolkata", locale="en-GB")
    blocked: list[str] = []

    def guard(route: Any) -> None:
        url = route.request.url
        host = urlsplit(url).hostname or ""
        if url.startswith(("data:", "blob:", "about:")) or host in LOCAL_HOSTS:
            route.continue_()
        else:
            blocked.append(host)
            route.abort()

    context.route("**/*", guard)
    try:
        page = context.new_page()
        page.goto(pair_url)
        assert urlsplit(page.url).path == "/kitchen", "D1 E2E: pairing did not end on /kitchen"
        cook = world.cook_day.isoformat()

        # 10:00 fake on the cook day: lunch, with the DRY RUN label.
        wait_rendered(page, cook, "lunch")
        wait_for(
            page,
            "(n) => document.querySelectorAll('#dishes .dish').length === n",
            2,
            "D1 E2E: lunch dishes never showed at fake 10:00 (no blank screen)",
        )
        shown, text = _dry_run_label(page)
        assert shown and "DRY RUN" in text.upper(), (
            "D1 E2E: with a non-zero offset the page must show the #dry-run label "
            f"(tech-design 6.10); shown={shown}, text={text!r}"
        )

        # 14:59 fake: still lunch.
        res = kit.cli("clock", "step", f"{4 * 60 + 59}m")
        assert res.code == 0, f"D1 E2E: clock step failed:\n{res.text}"
        page.reload()
        wait_rendered(page, cook, "lunch")

        # 15:00 and a bit fake: dinner (steps keep ticking, so step past 15:00 safely).
        res = kit.cli("clock", "step", "2m")
        assert res.code == 0, f"D1 E2E: clock step failed:\n{res.text}"
        page.reload()
        wait_rendered(page, cook, "dinner")
        wait_for(
            page,
            "(n) => document.querySelectorAll('#dishes .dish').length === n",
            1,
            "D1 E2E: dinner dishes never showed after the 15:00 switch",
        )

        # The Sunday: the no-cooking message.
        kit.set_clock(WORLD.ist_instant(world.sunday, 10, 0))
        page.reload()
        wait_rendered(page, world.sunday.isoformat(), "lunch")
        wait_for(
            page,
            "(text) => document.querySelector('#message')?.textContent.trim() === text",
            WORLD.SUNDAY_MESSAGE,
            "D1 E2E: the Sunday message never showed on the fake Sunday",
        )
        assert snapshot(page)["dishes"] == [], "D1 E2E: Sunday shows planned dishes"
    finally:
        context.close()
    assert not blocked, f"D1 E2E: the page tried to reach non-local hosts {sorted(set(blocked))}"


def test_D1_e2e_no_label_with_the_switch_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, browser: Any
) -> None:
    with K.make_kit("D1 E2E", tmp_path, monkeypatch) as kit:
        kit.media.mkdir(exist_ok=True)
        WORLD.seed(kit.db_path, kit.media)
        secret = secrets.token_hex(32)
        port = _free_port()
        log = tmp_path / "app.log"
        with log.open("wb") as log_file:
            proc = subprocess.Popen(  # noqa: S603
                [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1"]
                + ["--port", str(port)],
                cwd=REPO_ROOT,
                env=kit.env(switch=False, extra={"KITCHEN_SECRET": secret}),
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
        context = browser.new_context(timezone_id="Asia/Kolkata", locale="en-GB")
        try:
            _wait_up(port, proc, log)
            page = context.new_page()
            page.goto(f"http://localhost:{port}/k/{secret}")
            page.wait_for_selector("#today", state="attached")
            content = page.get_attribute(
                'meta[name="ladle-clock-offset"]', "content", timeout=5_000
            )
            assert content == "0", f"D1 E2E: switch off -> meta content 0, got {content!r}"
            shown, _ = _dry_run_label(page)
            assert not shown, "D1 E2E: the #dry-run label shows with the switch off"
        finally:
            context.close()
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

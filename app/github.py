"""Reads this repo's public state on GitHub, once a day (issue M4, tech-design 11.7).

The only caller of api.github.com: GET, no key, public data. Nothing here writes to GitHub. A
reading keeps workflow file names, numbers, times and bug keys, never a title or any other text:
what strangers can write on a public repo must not reach the database or a message.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import ssl
import time
from datetime import datetime, timedelta
from typing import Any

from app import clock

log = logging.getLogger(__name__)

HOST = "api.github.com"
REPO = "marvindeepthought/ladle"
_ROOT = f"/repos/{REPO}"
_HEADERS = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "app-health-check",  # GitHub refuses a request without one
    "X-GitHub-Api-Version": "2022-11-28",
}
SOCKET_TIMEOUT_S = 5.0
FETCH_MAX_S = 10.0
READ_MAX_S = 30.0  # the whole read; the alert job waits for it
MAX_BYTES = 1_000_000  # parsing takes several times this, on a 256 MB machine
CHUNK = 65_536

RERUNS_MAX = 5
RERUN_LOOKBACK = timedelta(hours=48)
OUR_EVENTS = frozenset({"push", "schedule", "workflow_dispatch"})
RED = frozenset({"failure", "timed_out", "startup_failure"})
ACCEPTED = "not_planned"
DUPLICATE = "duplicate"  # says nothing about the bug itself: its other issue does
_WORKFLOW = re.compile(r"[a-z0-9-]{1,40}")
_CODE = re.compile(r"[A-Za-z_]{1,60}|http_[0-9]{3}")
_KEY = re.compile(r"Bug ([0-9a-f]{8})\b")


class GitHubError(Exception):
    """GitHub didn't answer with 200 and JSON. Its text is a short code, never from the answer."""


def enabled() -> bool:
    """Only the live app reads GitHub: never a local run, a test or a dry run."""
    return bool(os.environ.get("FLY_APP_NAME")) and os.environ.get(clock.DRY_RUN_ENV) != "1"


def fetch(path: str) -> object:
    """The parsed JSON at `path`. Raises GitHubError for anything but a 200 with JSON."""
    stop = time.monotonic() + FETCH_MAX_S
    conn = http.client.HTTPSConnection(
        HOST, timeout=SOCKET_TIMEOUT_S, context=ssl.create_default_context()
    )
    try:
        conn.request("GET", path, headers=_HEADERS)
        response = conn.getresponse()
        if response.status != 200:  # a redirect is not followed either
            raise GitHubError(f"http_{response.status}")
        body = bytearray()
        while chunk := response.read1(CHUNK):
            body += chunk
            if len(body) > MAX_BYTES:
                raise GitHubError("too_big")
            if time.monotonic() > stop:
                raise GitHubError("too_slow")
        parsed: object = json.loads(body)
        return parsed
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise GitHubError(type(exc).__name__) from None
    finally:
        conn.close()


def _red(runs: list[dict[str, Any]]) -> list[str]:
    """Workflows whose newest finished run is red; `runs` is newest first."""
    newest: dict[str, str] = {}
    for run in runs:
        if run["status"] == "completed" and run["conclusion"] in RED | {"success"}:
            newest.setdefault(str(run["path"]), str(run["conclusion"]))
    names = set()
    for path, conclusion in newest.items():
        if conclusion in RED:
            stem = path.rpartition("/")[2].removesuffix(".yml")
            names.add(stem if _WORKFLOW.fullmatch(stem) else "other")
    return sorted(names)


def _issue(raw: dict[str, Any]) -> dict[str, Any]:
    key = _KEY.match(str(raw["title"]))
    return {"issue": int(raw["number"]), "key": key[1] if key else None}


def _stamp(value: object) -> str:
    """A time from an answer, checked to be one."""
    text = str(value)
    if datetime.fromisoformat(text).tzinfo is None:
        raise ValueError("time without an offset")
    return text


def _read(now: datetime) -> dict[str, Any]:
    stop = time.monotonic() + READ_MAX_S - FETCH_MAX_S

    def get(path: str) -> Any:
        if time.monotonic() > stop:
            raise GitHubError("too_slow")
        return fetch(_ROOT + path)

    def runs_at(path: str) -> list[dict[str, Any]]:
        # A stranger's pull request can come from a branch called main.
        return [run for run in get(path)["workflow_runs"] if run["event"] in OUR_EVENTS]

    runs = runs_at("/actions/runs?branch=main&per_page=30")
    again = [
        run
        for run in runs
        if run["conclusion"] == "success"
        and int(run["run_attempt"]) > 1
        and datetime.fromisoformat(run["updated_at"]) > now - RERUN_LOOKBACK
    ]
    reruns = []
    for run in again[:RERUNS_MAX]:
        before = get(f"/actions/runs/{int(run['id'])}/attempts/{int(run['run_attempt']) - 1}")
        if before["conclusion"] in RED:
            reruns.append({"id": int(run["id"]), "at": _stamp(run["updated_at"])})

    issues = "/issues?labels=bug&state={}&sort={}&direction={}&per_page=100"
    opened = get(issues.format("open", "created", "asc"))
    closed = get(issues.format("closed", "updated", "desc"))
    hardening = runs_at("/actions/workflows/hardening.yml/runs?branch=main&per_page=5")
    return {
        # The monthly hardening run may be older than the 30 newest.
        "red": _red([*runs, *hardening]),
        "reruns": reruns,
        "open": [
            _issue(raw) | {"created_at": _stamp(raw["created_at"])}
            for raw in opened
            if "pull_request" not in raw
        ],
        "closed": [
            issue
            | {
                "closed_at": _stamp(raw["closed_at"]),
                "accepted": raw.get("state_reason") == ACCEPTED,
            }
            for raw in closed
            if "pull_request" not in raw
            and raw.get("state_reason") != DUPLICATE
            and (issue := _issue(raw))["key"] is not None
        ],
        "hardening_at": _stamp(hardening[0]["created_at"]) if hardening else None,
    }


def read(now: datetime) -> tuple[dict[str, Any] | None, str | None]:
    """Today's reading, or None and a code for why some part of it failed. Never raises."""
    try:
        return _read(now), None
    except Exception as exc:  # noqa: BLE001 (the weekly message says "GitHub not read")
        code = str(exc) if type(exc) is GitHubError and _CODE.fullmatch(str(exc)) else None
        code = code or type(exc).__name__
        # Info, not warning: a warning here would be stored as one of Ladle's own bugs (11.4).
        log.info("GitHub not read: %s", code)
        return None, code

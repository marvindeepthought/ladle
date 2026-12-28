"""M4 Bug stream (GitHub issue #138): M4.1 to M4.4.

Criteria (the issue's own IDs):
    M4.1  screen errors (`client_error`) and stored server errors are one stream by signature.
    M4.2  errors in the 24 hours after a deploy against the 24 hours before: at least 3 more and
          at least double is a regression naming the release; a signature that returns after its
          issue was closed is one too.
    M4.3  each new signature gives one "Draft issue" link in the weekly message: a prefilled
          public-repo issue (title, `bug` label, codes, counts, times, release, a failing-test
          idea). The app never writes to GitHub.
    M4.4  once a day the app reads, without a key: red runs on main, runs that passed only on a
          re-run, open `bug` issues with age, the last hardening run. A failed read says
          "GitHub not read" and never blocks a job or message. A bug open over 30 days asks for
          a decision.

Interface contract: tech-design 11.7 (`app.bugs`: `stream`, `regressions`, `returned`, `drafts`,
`last_message`;
`app.github`: `fetch`, `read`, `enabled`, `GitHubError`; `health.draft_links`), 8.1
(`send_links`), 7.3 (the Sunday message), 11.6 (checks, rows, closing line), 11.4 (error store).

How it works: `World` is M3's healthy household (acceptance/test_m3_daily_checks.py) with stored
errors, deploys and a fake `github.fetch` added. Error rows are written by SQL in the time format
the real `errors.flush` writes (one real capture is made to learn it).

Test-author choices where the contract is open (stated so a reviewer can check them):
- "The signature that grew most" is taken among the signatures that are themselves worse.
- `health.evaluate` called directly uses the newest stored `health_days` reading, as the weekly
  message does; the daily run's own fresh reading is tested through the `alerts` job.
- Times in a reading may be any ISO 8601 text with an offset; they are compared as instants.
- `drafts` may return all links or only the first 8; the limit is tested on `draft_links`.
- The hardening run's `created_at` and `updated_at` are the same, since which one counts as its
  time is not said. Ties in frequency are avoided.
- What the retry stores after a day's row could not be stored is not said, only that GitHub
  isn't read again.
- Going back over failed Sundays is tested with 3 and 4 failed in a row (still named) and 5 (lost,
  as known-limits says).
- `error_new`, `error_stopped` and the `Bugs:` line look back past 7 days only in the weekly
  message, tested as a 7-day window, as the regressions check is. With no last message at all
  every bug is new there, as it is for the draft links.
- A failure code that is a class name is checked by its shape where the contract doesn't fix the
  class (an answer that isn't JSON, no connection). "1 MB" may be 1,000,000 or 1,048,576 bytes.
- `too_slow` is reached by moving Python's monotonic clock while a fake answer is read: 30 seconds
  for the whole read (section 10's table), 10 for one body (known-limits).
- "No database connection open" while reading GitHub is checked as: another writer can take the
  write lock at once, and no file of the database is open that wasn't before the job.
- The real `github.fetch` is tested below its HTTP library (http.client or httpx), so the test
  doesn't choose one.

Not checked here: the real answers of api.github.com, and a real wait (each request is checked to
have a timeout of at most 30 seconds).

Every Telegram, GitHub and model call goes to a fake; no network. All data is synthetic.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import http.client
import importlib
import importlib.util
import io
import json
import logging
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar
from urllib.parse import parse_qsl, urlsplit

import pytest


def _load_m3() -> ModuleType:
    path = Path(__file__).resolve().parent / "test_m3_daily_checks.py"
    spec = importlib.util.spec_from_file_location("m4_m3_world", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["m4_m3_world"] = module
    spec.loader.exec_module(module)
    return module


M3 = _load_m3()
app_modules_as_before = M3.app_modules_as_before  # autouse: each test loads the app afresh
ist, _ms, _parse = M3.ist, M3._ms, M3._parse
HOUR, DAY, WEEK = M3.HOUR, M3.DAY, M3.WEEK
MINUTE = timedelta(minutes=1)
NOW, SLOT, MARKER = M3.NOW, M3.SLOT, M3.MARKER
ACT, REC, GLITCH = "action", "recovered", "glitch"

REPO = "/repos/marvindeepthought/ladle"
NEW_CODES = (
    "regression regression_over bug_returned main_red main_rerun bug_old hardening_old"
    " github_unread"
).split()


def _need(name: str) -> ModuleType:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        pytest.fail(f"M4: cannot import {name} (tech-design 11.7): {exc!r}")


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:8]


def server_key(function: str, type_: str = "ValueError", area: str = "app.zz") -> str:
    return _hash(f"server|{type_}|app.zz_probe|{function}|{area}")


def screen_key(type_: str = "TypeError") -> str:
    return _hash(f"screen|{type_}")


def _z(at: datetime) -> str:
    """As GitHub writes a time."""
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- a fake GitHub


class FakeGitHub:
    """Stands in for `github.fetch`. Every text in its answers is the marker."""

    def __init__(self, now: datetime) -> None:
        self.runs: list[dict[str, Any]] = [run("ci", 1), run("kitchen-e2e", 2)]
        self.attempts: dict[tuple[int, int], str] = {}
        self.open: list[dict[str, Any]] = []
        self.closed: list[dict[str, Any]] = []
        self.hardening: list[dict[str, Any]] = [run("hardening", 3, at=now - 5 * DAY)]
        self.calls: list[str] = []
        self.answer: Callable[[str], Any] = self.route  # tests may replace it
        self.probe: Callable[[], None] = lambda: None

    def __call__(self, path: str) -> object:
        self.calls.append(path)
        self.probe()
        return self.answer(path)

    def route(self, path: str) -> Any:
        parts = urlsplit(path)
        assert parts.path.startswith(REPO + "/"), f"M4.4: only this repo is read: {path}"
        rest, query = parts.path.removeprefix(REPO), dict(parse_qsl(parts.query))
        issues = {"labels": "bug", "per_page": "100"}
        if rest == "/actions/runs" and query == {"branch": "main", "per_page": "30"}:
            return {"total_count": len(self.runs), "workflow_runs": self.runs}
        if found := re.fullmatch(r"/actions/runs/(\d+)/attempts/(\d+)", rest):
            number, attempt = int(found[1]), int(found[2])
            conclusion = self.attempts.get((number, attempt))
            assert conclusion, f"M4.4: no such attempt {path}"
            return run("ci", number, conclusion, attempt=attempt)
        if rest == "/issues" and query == {
            **issues, "state": "open", "sort": "created", "direction": "asc"
        }:  # fmt: skip
            return self.open
        if rest == "/issues" and query == {
            **issues, "state": "closed", "sort": "updated", "direction": "desc"
        }:  # fmt: skip
            return self.closed
        if rest == "/actions/workflows/hardening.yml/runs" and query == {
            "branch": "main", "per_page": "5"
        }:  # fmt: skip
            return {"total_count": len(self.hardening), "workflow_runs": self.hardening}
        raise AssertionError(f"M4.4: a path the contract doesn't list: {path}")


def run(
    workflow: str,
    number: int,
    conclusion: str | None = "success",
    *,
    at: datetime = NOW - 3 * HOUR,
    attempt: int = 1,
    event: str = "push",
) -> dict[str, Any]:
    return {
        "id": number,
        "name": MARKER,
        "display_title": MARKER,
        "path": f".github/workflows/{workflow}.yml",
        "head_branch": "main",
        "event": event,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "run_attempt": attempt,
        "created_at": _z(at),
        "updated_at": _z(at),
        "actor": {"login": MARKER},
        "head_commit": {"message": MARKER},
    }


def issue(
    number: int,
    title: str,
    *,
    created: datetime = NOW - 2 * DAY,
    closed: datetime | None = None,
    reason: str | None = None,
    pull: bool = False,
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "body": MARKER,
        "user": {"login": MARKER},
        "labels": [{"name": "bug"}],
        "state": "closed" if closed else "open",
        "state_reason": reason,
        "created_at": _z(created),
        "updated_at": _z(closed or created),
        "closed_at": _z(closed) if closed else None,
    } | ({"pull_request": {"url": MARKER}} if pull else {})


# --------------------------------------------------------------------------- the world


class World(M3.World):  # type: ignore[misc, name-defined]
    """M3's healthy household on Fly, with bugs, deploys and GitHub."""

    _error_spec: ClassVar[str | None] = None

    def __init__(self, tmp_path: Path, mp: pytest.MonkeyPatch, now: datetime = NOW) -> None:
        self.bugs, self.github = _need("app.bugs"), _need("app.github")
        super().__init__(tmp_path, mp, now)
        self.gh = FakeGitHub(now)
        mp.setattr(self.github, "fetch", self.gh)
        mp.setenv("FLY_APP_NAME", "ladle-test")
        if World._error_spec is None:
            self.error("app.learn", now)
            seen = self.rows("SELECT first_seen FROM error_signatures")[0]["first_seen"]
            World._error_spec = self._spec(seen)
            self.sql("DELETE FROM error_counts")
            self.sql("DELETE FROM error_signatures")

    def boot(self, at: datetime, release: str) -> None:
        self.sql(
            "INSERT INTO boots (started_at, release, after_crash) VALUES (?, ?, 0)",
            _ms(at),
            release,
        )

    def sig(
        self,
        function: str,
        *seen: tuple[datetime, str, int],
        type_: str = "ValueError",
        area: str = "app.zz",
        line: int = 7,
    ) -> str:
        """One stored signature, seen n times at each time by that release; returns its key."""
        seen = tuple(sorted(seen, key=lambda s: s[0]))
        spec = World._error_spec
        self.sql(
            "INSERT INTO error_signatures (type, module, function, area, line, first_seen,"
            " last_seen, count, first_release, last_release)"
            " VALUES (?, 'app.zz_probe', ?, ?, ?, ?, ?, ?, ?, ?)",
            type_,
            function,
            area,
            line,
            seen[0][0].astimezone(UTC).isoformat(timespec=spec),
            seen[-1][0].astimezone(UTC).isoformat(timespec=spec),
            sum(n for _, _, n in seen),
            seen[0][1],
            seen[-1][1],
        )
        row = self.rows("SELECT MAX(id) AS id FROM error_signatures")[0]["id"]
        counts: dict[tuple[str, str], int] = {}
        for at, release, n in seen:
            minute = at.astimezone(UTC).isoformat(timespec="minutes")
            counts[minute, release] = counts.get((minute, release), 0) + n
        self.many(
            "INSERT INTO error_counts (signature_id, minute, release, n) VALUES (?, ?, ?, ?)",
            [(row, minute, release, n) for (minute, release), n in counts.items()],
        )
        return server_key(function, type_, area)

    def screen(self, *ats: datetime, message: str = "TypeError") -> str:
        rows = []
        for at in ats:
            payload = {"message": message, "load_ms": 120}
            # The device's own clock is days off: only server_ts may count.
            row = list(self._event("client_error", at, payload, device_ts=at - 20 * DAY))
            row[3] = "kitchen"
            rows.append(tuple(row))
        self._store_events(rows)
        return screen_key(message)

    def store_reading(self, reading: dict[str, Any] | None, day: str | None = None) -> None:
        """Put a GitHub reading in a stored day (the newest unless named)."""
        day = day or max(self.day_rows())
        vitals = json.loads(self.day_rows()[day]["vitals"]) | {"github": reading}
        self.must("UPDATE health_days SET vitals = ? WHERE date = ?", json.dumps(vitals), day)

    @contextlib.contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def stream(self) -> list[Any]:
        with self.conn() as conn:
            return list(self.bugs.stream(conn))

    def of(self, check: str, window: timedelta = DAY, now: datetime | None = None) -> list[Any]:
        """The findings of one check as (code, level, mark, params)."""
        found = self.findings(window, now)
        failed = [f.params for f in found if f.code == "check_failed"]
        assert not failed, f"M4: a check raised: {failed}"
        return [M3._as_tuple(f)[1:] for f in found if f.check == check]


Make = Callable[..., World]


@pytest.fixture
def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Make:
    return lambda now=NOW: World(tmp_path, monkeypatch, now)


def reading(now: datetime = NOW, **parts: Any) -> dict[str, Any]:
    """A stored GitHub reading with nothing wrong, changed by `parts`."""
    return {
        "red": [],
        "reruns": [],
        "open": [],
        "closed": [],
        "hardening_at": _z(now - 5 * DAY),
    } | parts


def open_issue(number: int, key: str | None, created: datetime = NOW - 2 * DAY) -> dict[str, Any]:
    return {"issue": number, "created_at": _z(created), "key": key}


def closed_issue(
    number: int, key: str, closed: datetime, *, accepted: bool = False
) -> dict[str, Any]:
    return {"issue": number, "closed_at": _z(closed), "key": key, "accepted": accepted}


# =========================================================================== M4.1 one stream


def test_M4_1_screen_and_server_errors_are_one_stream_by_signature(make: Make) -> None:
    w = make()
    w.boot(ist(12, 8), "r1")
    w.boot(ist(13, 8), "r2")
    alpha = w.sig("alpha", (ist(12, 9), "r1", 2), (ist(13, 10), "r2", 3), line=41)
    typed = w.screen(ist(11, 10), ist(12, 10), ist(13, 12))
    beta = w.sig("beta", (ist(10, 9), "local", 1), area="route:/kitchen", line=5)

    def server(function: str, area: str, line: int) -> dict[str, Any]:
        return {"kind": "server", "type": "ValueError", "place": f"app.zz_probe.{function}",
                "area": area, "line": line}  # fmt: skip

    want = [
        {"key": beta, **server("beta", "route:/kitchen", 5),
         "first_seen": ist(10, 9), "last_seen": ist(10, 9), "count": 1,
         "first_release": "local", "last_release": "local"},
        {"key": typed, "kind": "screen", "type": "TypeError", "place": "kitchen screen",
         "area": "kitchen screen", "line": 0,
         "first_seen": ist(11, 10), "last_seen": ist(13, 12), "count": 3,
         "first_release": "local", "last_release": "r2"},
        {"key": alpha, **server("alpha", "app.zz", 41),
         "first_seen": ist(12, 9), "last_seen": ist(13, 10), "count": 5,
         "first_release": "r1", "last_release": "r2"},
    ]  # fmt: skip
    got = w.stream()
    assert [{name: getattr(b, name) for name in want[0]} for b in got] == want
    for bug in got:
        assert bug.first_seen.utcoffset() == bug.last_seen.utcoffset() == timedelta(0)
        with pytest.raises(dataclasses.FrozenInstanceError):
            bug.count = 9


def test_M4_1_nothing_stored_is_an_empty_stream(make: Make) -> None:
    assert make().stream() == []


def test_M4_1_a_real_capture_is_in_the_stream_and_its_line_is_not_in_the_key(make: Make) -> None:
    w = make()
    w.error("app.zz", NOW - 2 * HOUR, NOW - HOUR)
    (bug,) = w.stream()
    row = w.rows("SELECT * FROM error_signatures")[0]
    assert bug.place == f"{row['module']}.{row['function']}"
    assert (bug.type, bug.area, bug.count) == ("M3Failure", "app.zz", 2)
    assert abs(bug.last_seen - (NOW - HOUR)) < MINUTE
    assert bug.key == _hash(f"server|M3Failure|{row['module']}|{row['function']}|app.zz")
    w.must("UPDATE error_signatures SET line = line + 40, last_release = 'r9'")
    assert w.stream()[0].key == bug.key, "M4.1: a deploy that moves lines keeps the key"


def test_M4_1_a_screen_message_that_is_not_a_type_name_counts_as_error(make: Make) -> None:
    w = make()
    longest = "E" * 40
    not_names = (
        f"TypeError: cannot read {MARKER}",
        MARKER,
        "E" * 41,
        "Type_Error",
        "TypeError2",
        "TypeError\n",
        "T\u00ffpeError",
        "\u0b85\u0b86",
    )
    for n, message in enumerate(not_names):
        w.screen(ist(12, 9) + n * HOUR, message=message)
    w.screen(ist(13, 9), message="error")
    w.screen(ist(13, 10), message=longest)
    got = w.stream()
    assert [(b.type, b.count) for b in got] == [("error", len(not_names) + 1), (longest, 1)]
    assert [b.key for b in got] == [screen_key("error"), screen_key(longest)]
    assert MARKER not in repr(got)


def test_M4_1_a_screen_error_before_any_stored_start_has_an_unknown_release(make: Make) -> None:
    w = make()
    w.must("UPDATE boots SET started_at = ?", _ms(ist(12)))
    w.screen(ist(11, 9), ist(12, 9))
    (bug,) = w.stream()
    assert (bug.first_release, bug.last_release) == ("unknown", "local")


def test_M4_1_new_and_stopped_errors_count_both_kinds(make: Make) -> None:
    w = make()
    w.sig("alpha", (NOW - 2 * HOUR, "local", 1))
    w.screen(NOW - 3 * DAY, NOW - HOUR)
    w.screen(NOW - 2 * DAY, message="RangeError")
    w.screen(NOW - 8 * DAY, NOW - HOUR, message="SyntaxError")  # an old one
    assert w.of("errors") == [
        ("error_new", ACT, GLITCH, {"n": 2}),
        ("error_stopped", REC, None, {"n": 1}),
    ]


# =========================================================================== M4.2 regressions

D = NOW - 20 * HOUR  # a deploy
OLD = NOW - 40 * HOUR  # a deploy whose 24 hours are over
Seen = tuple[datetime, str, int]


@dataclass(frozen=True)
class Deploys:
    """Errors around deploys, and the regressions they make."""

    boots: tuple[tuple[datetime, str], ...]
    server: dict[str, tuple[Seen, ...]] = field(default_factory=dict)
    screen: tuple[datetime, ...] = ()
    want: tuple[tuple[str, str | None, int, int, bool], ...] = ()
    window: timedelta = WEEK


def _around(before: int, after: int) -> tuple[Seen, ...]:
    pair = ((D - 2 * HOUR, "local", before), (D + HOUR, "r1", after))
    return tuple(seen for seen in pair if seen[2])


def _one(before: int, after: int, *, worse: bool) -> Deploys:
    want = ((("r1", server_key("alpha"), before, after, True),)) if worse else ()
    return Deploys(((D, "r1"),), {"alpha": _around(before, after)}, want=want)


ALPHA, BETA = server_key("alpha"), server_key("beta")
NOON = ist(12, 12)
MID = ist(13, 7, 31, 20)  # a deploy in the middle of a minute
MID_MINUTE = ist(13, 7, 31)

DEPLOYS = {
    "0_to_3": _one(0, 3, worse=True),
    "0_to_2": _one(0, 2, worse=False),
    "3_to_6": _one(3, 6, worse=True),
    "2_to_5": _one(2, 5, worse=True),
    "3_more_but_not_double": _one(4, 7, worse=False),
    "double_but_not_3_more": _one(2, 4, worse=False),
    "fewer": _one(6, 1, worse=False),
    "within_the_first_hours": Deploys(
        ((NOW - HOUR, "r1"),),
        {"alpha": ((NOW - HOUR / 2, "r1", 3),)},
        want=(("r1", ALPHA, 0, 3, True),),
    ),
    "one_per_deploy_the_one_that_grew_most": Deploys(
        ((D, "r1"),),
        {"alpha": _around(0, 3), "beta": _around(1, 6)},
        want=(("r1", BETA, 1, 6, True),),
    ),
    "a_bigger_rise_that_is_not_double_is_not_named": Deploys(
        ((D, "r1"),),
        {"alpha": _around(0, 3), "beta": _around(10, 16)},
        want=(("r1", ALPHA, 0, 3, True),),
    ),
    "only_all_errors_together": Deploys(
        ((D, "r1"),),
        {"alpha": _around(0, 2), "beta": _around(1, 2)},
        want=(("r1", None, 1, 4, True),),
    ),
    "all_errors_together_not_worse": Deploys(
        ((D, "r1"),), {"alpha": _around(1, 2), "beta": _around(1, 2)}
    ),
    "a_screen_error": Deploys(
        ((D, "r1"),),
        screen=(D + HOUR, D + 2 * HOUR, D + 3 * HOUR),
        want=(("r1", screen_key(), 0, 3, True),),
    ),
    "server_and_screen_together": Deploys(
        ((D, "r1"),),
        {"alpha": _around(0, 2)},
        screen=(D + HOUR, D + 2 * HOUR),
        want=(("r1", None, 0, 4, True),),
    ),
    "the_24_hour_edges": Deploys(
        ((NOON, "r1"),),
        {
            "alpha": (
                (NOON - DAY - MINUTE, "local", 9),
                (NOON - DAY, "local", 1),
                (NOON + DAY - MINUTE, "r1", 4),
                (NOON + DAY, "r1", 9),
            )
        },
        want=(("r1", ALPHA, 1, 4, True),),
    ),
    "after_ends_at_the_next_deploy": Deploys(
        ((D, "r1"), (D + 2 * HOUR, "r2")),
        {"alpha": ((D + HOUR, "r1", 2), (D + 3 * HOUR, "r2", 2))},
    ),
    "two_worse_deploys_oldest_first": Deploys(
        ((D, "r1"), (D + 2 * HOUR, "r2")),
        {"alpha": ((D + HOUR, "r1", 3), (D + 3 * HOUR, "r2", 6))},
        want=(("r1", ALPHA, 0, 3, True), ("r2", ALPHA, 3, 6, True)),
    ),
    "a_restart_is_not_a_deploy": Deploys(
        ((D - 30 * HOUR, "r1"), (D, "r1")), {"alpha": ((D + HOUR, "r1", 5),)}
    ),
    "going_back_to_an_older_release_is_a_deploy": Deploys(
        ((D - 30 * HOUR, "r1"), (D, "local")),
        {"alpha": ((D + HOUR, "local", 3),)},
        want=(("local", ALPHA, 0, 3, True),),
    ),
    "same_minute_old_release_is_before": Deploys(
        ((MID, "r1"),), {"alpha": ((MID_MINUTE, "local", 3), (MID + HOUR, "r1", 3))}
    ),
    "same_minute_new_release_is_after": Deploys(
        ((MID, "r1"),),
        {"alpha": ((MID_MINUTE, "local", 3), (MID + timedelta(seconds=20), "r1", 6))},
        want=(("r1", ALPHA, 3, 6, True),),
    ),
    "same_minute_on_the_screen": Deploys(
        ((MID, "r1"),),
        screen=(
            MID - timedelta(seconds=10),
            *[MID + timedelta(seconds=10 + n) for n in range(4)],
        ),
        want=(("r1", screen_key(), 1, 4, True),),
    ),
    "over_when_not_seen_for_24_hours": Deploys(
        ((OLD, "r1"),),
        {"alpha": ((OLD + HOUR, "r1", 3),), "beta": ((NOW - HOUR, "r1", 1),)},
        want=(("r1", ALPHA, 0, 3, False),),
    ),
    "together_active_while_any_error_is_seen": Deploys(
        ((OLD, "r1"),),
        {
            "alpha": ((OLD + HOUR, "r1", 2),),
            "beta": ((OLD + HOUR, "r1", 2),),
            "gamma": ((NOW - HOUR, "r1", 1),),
        },
        want=(("r1", None, 0, 4, True),),
    ),
    "together_over": Deploys(
        ((OLD, "r1"),),
        {"alpha": ((OLD + HOUR, "r1", 2),), "beta": ((OLD + HOUR, "r1", 2),)},
        want=(("r1", None, 0, 4, False),),
    ),
    "over_before_the_window": Deploys(
        ((NOW - 2 * DAY, "r1"),),
        {"alpha": ((NOW - 2 * DAY + HOUR, "r1", 3),)},
        window=DAY,
    ),
    "just_in_the_window": Deploys(
        ((NOW - 2 * DAY + MINUTE, "r1"),),
        {"alpha": ((NOW - 2 * DAY + HOUR, "r1", 3),)},
        want=(("r1", ALPHA, 0, 3, False),),
        window=DAY,
    ),
}


def _apply(w: World, case: Deploys) -> None:
    for at, release in case.boots:
        w.boot(at, release)
    for function, seen in case.server.items():
        w.sig(function, *seen)
    if case.screen:
        w.screen(*case.screen)


@pytest.mark.parametrize("name", list(DEPLOYS))
def test_M4_2_errors_after_a_deploy_against_the_day_before(make: Make, name: str) -> None:
    case = DEPLOYS[name]
    w = make()
    _apply(w, case)
    with w.conn() as conn:
        found = w.bugs.regressions(conn, NOW.astimezone(UTC), (NOW - case.window).astimezone(UTC))
    got = tuple((r.release, r.key, r.before, r.after, r.active) for r in found)
    assert got == case.want, f"M4.2 {name}"
    # The check says the same: needs action while it goes on, recovered once it stopped.
    assert w.of("regressions", case.window) == [
        (
            "regression" if active else "regression_over",
            ACT if active else REC,
            GLITCH if active else None,
            {"release": release, "key": key, "before": before, "after": after},
        )
        for release, key, before, after, active in case.want
    ]


def test_M4_2_the_oldest_start_is_not_a_deploy(make: Make) -> None:
    w = make()
    w.must("UPDATE boots SET started_at = ?", _ms(D))
    w.sig("alpha", (D + HOUR, "local", 9))
    assert w.of("regressions", WEEK) == []


CLOSED = NOW - 3 * DAY
FIRST = NOW - 9 * DAY


@dataclass(frozen=True)
class Back:
    """A signature first seen 9 days ago, seen again at `seen`; its issues; is it back?"""

    issues: Callable[[str], dict[str, Any]]
    want: int | None = None  # the issue number
    seen: tuple[datetime, ...] = (NOW - 2 * HOUR,)
    window: timedelta = DAY


BACK = {
    "seen_after_its_issue_was_closed": Back(
        lambda k: {"closed": [closed_issue(7, k, CLOSED)]}, want=7
    ),
    "not_seen_since": Back(
        lambda k: {"closed": [closed_issue(7, k, CLOSED)]},
        seen=(CLOSED - HOUR,),
        window=WEEK,
    ),
    "seen_since_but_before_the_window": Back(
        lambda k: {"closed": [closed_issue(7, k, CLOSED)]}, seen=(CLOSED + HOUR,)
    ),
    "seen_since_in_the_week": Back(
        lambda k: {"closed": [closed_issue(7, k, CLOSED)]},
        want=7,
        seen=(CLOSED + HOUR,),
        window=WEEK,
    ),
    "in_the_window_but_closed_later": Back(lambda k: {"closed": [closed_issue(7, k, NOW - HOUR)]}),
    "an_open_issue_has_it": Back(
        lambda k: {"closed": [closed_issue(7, k, CLOSED)], "open": [open_issue(9, k)]}
    ),
    "another_bugs_open_issue_does_not": Back(
        lambda k: {
            "closed": [closed_issue(7, k, CLOSED)],
            "open": [open_issue(9, "0" * 8), open_issue(10, None)],
        },
        want=7,
    ),
    "closed_as_accepted": Back(lambda k: {"closed": [closed_issue(7, k, CLOSED, accepted=True)]}),
    "the_newest_closed_issue_is_accepted": Back(
        lambda k: {
            "closed": [
                closed_issue(9, k, CLOSED, accepted=True),
                closed_issue(7, k, CLOSED - DAY),
            ]
        }
    ),
    "accepted_once_then_fixed": Back(
        lambda k: {
            "closed": [
                closed_issue(7, k, CLOSED - DAY, accepted=True),
                closed_issue(9, k, CLOSED),
            ]
        },
        want=9,
    ),
    "seen_between_two_closed_issues": Back(
        lambda k: {"closed": [closed_issue(7, k, CLOSED - DAY), closed_issue(9, k, CLOSED)]},
        seen=(CLOSED - HOUR,),
        window=WEEK,
    ),
    "never_had_an_issue": Back(lambda k: {"closed": [closed_issue(7, "0" * 8, CLOSED)]}),
}


@pytest.mark.parametrize("kind", ["server", "screen"])
@pytest.mark.parametrize("name", list(BACK))
def test_M4_2_a_bug_that_returns_after_its_issue_was_closed(
    make: Make, name: str, kind: str
) -> None:
    case = BACK[name]
    w = make()
    if kind == "server":
        key = w.sig("alpha", (FIRST, "local", 1), *[(at, "r2", 1) for at in case.seen])
        release = "r2"
    else:
        key, release = w.screen(FIRST, *case.seen), "local"
    read = reading(**case.issues(key))
    with w.conn() as conn:
        now, since = NOW.astimezone(UTC), (NOW - case.window).astimezone(UTC)
        got = [(r.key, r.issue, r.release) for r in w.bugs.returned(conn, read, now, since)]
        assert got == ([(key, case.want, release)] if case.want else []), f"M4.2 {name}"
        assert w.bugs.returned(conn, None, now, since) == [], "M4.2: no reading, none known"
    w.store_reading(read)
    assert w.of("regressions", case.window) == (
        [("bug_returned", ACT, GLITCH, {"key": key, "issue": case.want, "release": release})]
        if case.want
        else []
    )


LAST_READ = ist(10, 3, 30, 20)  # the reading last Sunday's message used
LAST_SLOT = SLOT - WEEK

# (closed, seen) on the Sunday of the last message -> is it back in this one?
GAP = {
    "closed_and_seen_after_the_reading": (ist(10, 12), ist(10, 15), True),
    "closed_before_the_reading": (ist(10, 2), ist(10, 15), False),  # that message knew
    "seen_before_it_was_closed": (ist(10, 15), ist(10, 12), False),
}


@pytest.mark.parametrize("name", list(GAP))
def test_M4_2_a_bug_back_between_the_last_reading_and_its_message_is_not_lost(
    make: Make, name: str
) -> None:
    closed, seen, back = GAP[name]
    w = make(SLOT)
    key = w.sig("alpha", (ist(5, 9), "local", 1), (seen, "r2", 1))
    read = reading(SLOT, closed=[closed_issue(7, key, closed)])
    now, since, read_since = (t.astimezone(UTC) for t in (SLOT, LAST_SLOT, LAST_READ))
    with w.conn() as conn:
        found = w.bugs.returned(conn, read, now, since, read_since=read_since)
        assert [(r.key, r.issue, r.release) for r in found] == ([(key, 7, "r2")] if back else [])
        assert w.bugs.returned(conn, read, now, since) == [], "M4.2: only with read_since"
    w.store_reading(reading(LAST_SLOT), "2027-01-10")
    w.store_reading(read)
    assert w.of("regressions", WEEK) == (
        [("bug_returned", ACT, GLITCH, {"key": key, "issue": 7, "release": "r2"})] if back else []
    )


def _sunday(weeks_ago: int) -> datetime:
    """The Sunday message of that many weeks ago; `make(SLOT)` is this week's."""
    return SLOT - weeks_ago * WEEK


@dataclass(frozen=True)
class Failed:
    """Rows of earlier days (by the message they were for, and days before it), and a bug that
    came back on `seen` after its issue was closed on `closed`: is it named this Sunday?"""

    rows: dict[tuple[int, int], str]  # "good", "failed" (null) or "off" (no reading at all)
    closed: datetime
    seen: datetime
    back: bool


# Closed and back between the messages of two weeks ago and one week ago.
MONDAY, WEDNESDAY = _sunday(2) + DAY, _sunday(2) + 3 * DAY
ROW_DAY = _sunday(2) - timedelta(hours=21, minutes=30)  # that Sunday, 00:00; its row is 03:30:20

FAILED_SUNDAYS = {
    "last_sunday_failed": Failed({(1, 0): "failed", (2, 0): "good"}, MONDAY, WEDNESDAY, True),
    "last_sunday_was_good": Failed({(1, 0): "good", (2, 0): "good"}, MONDAY, WEDNESDAY, False),
    "last_sunday_was_not_read": Failed({(1, 0): "off", (2, 0): "good"}, MONDAY, WEDNESDAY, True),
    "last_sunday_has_no_row": Failed({(2, 0): "good"}, MONDAY, WEDNESDAY, True),
    "the_saturday_row_stood_in": Failed({(1, 1): "good", (2, 0): "good"}, MONDAY, WEDNESDAY, False),
    "the_friday_row_was_over_48_hours_old": Failed(
        {(1, 2): "good", (2, 0): "good"}, MONDAY, WEDNESDAY, True
    ),
    "failed_after_a_good_saturday": Failed(
        {(1, 0): "failed", (1, 1): "good", (2, 0): "good"}, MONDAY, WEDNESDAY, True
    ),
    "back_between_the_last_good_reading_and_its_message": Failed(
        {(1, 0): "failed", (2, 0): "good"}, ROW_DAY + 12 * HOUR, ROW_DAY + 15 * HOUR, True
    ),
    "the_last_good_message_knew": Failed(
        {(1, 0): "failed", (2, 0): "good"}, ROW_DAY + 2 * HOUR, ROW_DAY + 15 * HOUR, False
    ),
    "only_back_to_the_newest_good_one": Failed(
        {(1, 0): "failed", (2, 0): "good", (3, 0): "good"},
        _sunday(3) + DAY,
        _sunday(3) + 3 * DAY,
        False,
    ),
    "three_failed_in_a_row": Failed(
        {**{(n, 0): "failed" for n in (1, 2, 3)}, (4, 0): "good"},
        _sunday(4) + DAY,
        _sunday(4) + 3 * DAY,
        True,
    ),
    "four_failed_in_a_row": Failed(
        {**{(n, 0): "failed" for n in (1, 2, 3, 4)}, (5, 0): "good"},
        _sunday(5) + DAY,
        _sunday(5) + 3 * DAY,
        True,
    ),
    "further_back_than_the_limit": Failed(
        {**{(n, 0): "failed" for n in (1, 2, 3, 4, 5)}, (6, 0): "good"},
        _sunday(6) + DAY,
        _sunday(6) + 3 * DAY,
        False,
    ),
}


def _earlier_rows(w: World, rows: dict[tuple[int, int], str]) -> None:
    """Only these rows up to last Sunday."""
    w.must("DELETE FROM health_days WHERE date <= ?", _sunday(1).date().isoformat())
    for (weeks, days), kind in rows.items():
        day = _sunday(weeks) - days * DAY
        stored = {"good": {"github": reading(day)}, "failed": {"github": None}, "off": {}}[kind]
        w.health_row(day.date(), **stored)


@pytest.mark.parametrize("name", list(FAILED_SUNDAYS))
def test_M4_2_a_failed_sunday_reading_delays_a_returned_bug_and_does_not_lose_it(
    make: Make, name: str
) -> None:
    case = FAILED_SUNDAYS[name]
    w = make(SLOT)
    _earlier_rows(w, case.rows)
    key = w.sig("alpha", (_sunday(8), "local", 1), (case.seen, "r2", 1))
    w.store_reading(reading(SLOT, closed=[closed_issue(7, key, case.closed)]))
    found = {"key": key, "issue": 7, "release": "r2"}
    assert w.of("regressions", WEEK) == (
        [("bug_returned", ACT, GLITCH, found)] if case.back else []
    ), f"M4.2 {name}"
    assert w.of("regressions", DAY) == [], "M4.2: only the weekly check looks further back"


def test_M4_2_a_failed_sunday_reading_does_not_repeat_an_old_regression(make: Make) -> None:
    w = make(SLOT)
    _earlier_rows(w, {(1, 0): "failed", (2, 0): "good"})
    w.store_reading(reading(SLOT))
    w.boot(MONDAY, "r1")
    w.sig("alpha", (MONDAY + HOUR, "r1", 3))
    assert w.of("regressions", WEEK) == [], "M4.2: last Sunday's message had it, read or not"


# ================================================================ M4.3 the last Sunday message


def _health_starts(w: World, day: int) -> None:
    """The Health section came with a deploy before that day of January: no earlier row."""
    w.must("DELETE FROM health_days WHERE date < ?", f"2027-01-{day:02d}")


def _bugs_from_before(w: World) -> tuple[str, str]:
    """Two bugs first seen before the cost line of 10 Jan: one goes on, one stopped."""
    return (
        w.sig("alpha", (ist(5, 9), "local", 1), (ist(17, 12), "local", 4)),
        w.sig("beta", (ist(6, 9), "local", 1), (ist(12, 9), "local", 1)),
    )


def _last(w: World, now: datetime) -> datetime | None:
    if not hasattr(w.bugs, "last_message"):
        pytest.fail("M4.3: app.bugs has no last_message (tech-design 11.7)")
    with w.conn() as conn:
        found: datetime | None = w.bugs.last_message(conn, now.astimezone(UTC))
    if found is not None:
        assert found.utcoffset() == timedelta(0), "M4.3: an aware UTC time"
    return found


def test_M4_3_the_last_message_is_the_newest_one_that_had_a_health_section(make: Make) -> None:
    w = make(SLOT)  # cost lines on 3 and 10 Jan at 21:31, rows from 4 Jan
    tenth = ist(10, 21, 31)
    assert _last(w, SLOT) == tenth
    assert _last(w, tenth + timedelta(milliseconds=1)) == tenth
    assert _last(w, tenth) is None, "M4.3: before now; the line of 3 Jan had no Health section"
    row = "UPDATE health_days SET created_at = ? WHERE date = (SELECT MIN(date) FROM health_days)"
    _health_starts(w, 10)
    w.must(row, _ms(tenth))
    assert _last(w, SLOT) == tenth, "M4.3: at the first row's time counts"
    w.must(row, _ms(tenth + timedelta(milliseconds=1)))
    assert _last(w, SLOT) is None
    w.must("DELETE FROM health_days")
    assert _last(w, SLOT) is None


def test_M4_3_a_cost_line_from_before_the_health_section_told_of_no_bug(make: Make) -> None:
    w = make(SLOT)
    _health_starts(w, 11)
    alpha, beta = _bugs_from_before(w)
    w.store_reading(reading(SLOT))
    assert w.of("errors", WEEK) == [
        ("error_new", ACT, GLITCH, {"n": 1}),
        ("error_stopped", REC, None, {"n": 1}),
    ], "M4.3: both are news to him, though they are older than 7 days"
    assert w.of("errors", DAY) == [], "11.6: a daily run looks back 7 days"
    text = w.sunday()
    assert [label for label, _ in w.links] == [f"Draft issue {alpha}", f"Draft issue {beta}"]
    assert "Bugs: 2 new, 1 still happening, 0 regressions, 0 open." in text.splitlines()

    # That message had the section, so the next one doesn't tell of the same bugs again.
    later = SLOT + WEEK
    w.fill(SLOT, later)
    w.screen(ist(24, 9), message="RangeError")
    went_on = ist(24, 9).astimezone(UTC).isoformat(timespec=World._error_spec)
    w.must("UPDATE error_signatures SET last_seen = ?, count = count + 9", went_on)
    text = w.sunday(later)
    assert [label for label, _ in w.links] == [f"Draft issue {screen_key('RangeError')}"]
    assert "Bugs: 1 new, 1 still happening, " in text


def test_M4_3_a_message_with_the_health_section_told_of_its_bugs(make: Make) -> None:
    w = make(SLOT)  # rows from 4 Jan, so the message of 10 Jan had the section
    _bugs_from_before(w)
    w.store_reading(reading(SLOT))
    assert w.of("errors", WEEK) == []
    assert _links(w) == ([], 0)


def test_M4_3_without_any_message_every_bug_is_counted_as_new(make: Make) -> None:
    w = make(SLOT)
    w.must("DELETE FROM runs WHERE kind = 'cost_weekly'")
    _bugs_from_before(w)
    w.store_reading(reading(SLOT))
    assert [(code, params) for code, _, _, params in w.of("errors", WEEK)] == [
        ("error_new", {"n": 1}),
        ("error_stopped", {"n": 1}),
    ]
    assert "Bugs: 2 new, 1 still happening, 0 regressions, 0 open." in w.section()


def test_M4_3_after_a_missed_sunday_new_means_since_the_last_message(make: Make) -> None:
    w = make(SLOT)
    w.health_row(ist(3).date())  # so the message of 3 Jan had the section
    w.must("DELETE FROM runs WHERE kind = 'cost_weekly' AND started_at > ?", _ms(ist(9)))
    w.sig("told", (ist(3, 12), "local", 1), (ist(17, 12), "local", 1))
    w.sig("told_and_gone", (ist(3, 13), "local", 1))
    untold = w.sig("untold", (ist(3, 23), "local", 1), (ist(17, 12), "local", 1))
    w.store_reading(reading(SLOT))
    assert w.of("errors", WEEK) == [("error_new", ACT, GLITCH, {"n": 1})]
    assert [d.key for d in _links(w)[0]] == [untold]
    assert "Bugs: 1 new, 1 still happening, 0 regressions, 0 open." in w.section()


# ------------------------------------------------------------------ M4.3 bugs with an issue


def test_M4_3_a_filed_bug_needs_no_action_but_is_still_counted(make: Make) -> None:
    w = make(SLOT)
    seen = (ist(17, 12), "local", 1)
    keys = [w.sig(name, seen) for name in ("open", "closed", "accepted", "unfiled")]
    gone = w.sig("gone", (ist(13, 9), "local", 1))
    issues = {
        "open": [open_issue(5, keys[0]), open_issue(6, None), open_issue(9, gone)],
        "closed": [
            closed_issue(7, keys[1], ist(17, 13)),
            closed_issue(8, keys[2], ist(13), accepted=True),
        ],
    }
    w.store_reading(reading(SLOT, **issues))
    stopped = ("error_stopped", REC, None, {"n": 1})  # filed or not
    for window in (DAY, WEEK):
        assert w.of("errors", window) == [("error_new", ACT, GLITCH, {"n": 1}), stopped]

    w.store_reading(None)
    assert w.of("errors", WEEK) == [("error_new", ACT, GLITCH, {"n": 4}), stopped], (
        "M4.3: with no reading, none is known to be filed"
    )

    issues["open"].append(open_issue(10, keys[3]))
    w.store_reading(reading(SLOT, **issues))
    assert w.of("errors", WEEK) == [stopped]
    assert "Bugs: 5 new, 4 still happening, 0 regressions, 4 open, the oldest 5 days." in (
        w.section()
    ), "M4.3: the closing line counts filed bugs too"


@pytest.mark.parametrize("state", ["open", "closed", "unread"])
def test_M4_3_the_daily_run_knows_a_filed_bug_from_its_own_reading(make: Make, state: str) -> None:
    w = make()
    key = w.sig("alpha", (NOW - 2 * HOUR, "local", 1))
    title = f"Bug {key}: synthetic"
    if state == "open":
        w.gh.open = [issue(5, title)]
    elif state == "closed":
        w.gh.closed = [issue(5, title, closed=NOW - HOUR, reason="completed")]
    else:
        w.gh.open = [issue(5, title)]
        _broken(w, "/hardening.yml/", "error")
    w.alert_job(NOW)
    row = w.day_row()
    codes = [f["code"] for f in row["findings"]]
    if state == "unread":
        assert codes == ["error_new", "github_unread"]
    else:
        assert codes == [] and row["verdict"] == "ok"


# =========================================================================== M4.3 draft links


def _fields(url: str) -> dict[str, str]:
    """The prefilled issue's fields; the link must be a safe, whole one."""
    assert len(url) <= 1500, f"M4.3: a link of {len(url)} characters"
    assert url.isascii() and not re.search(r"\s", url)
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc) == ("https", "github.com")
    assert parts.path == "/marvindeepthought/ladle/issues/new"
    pairs = parse_qsl(parts.query, strict_parsing=True, errors="strict")
    fields = dict(pairs)
    assert len(pairs) == 3 and set(fields) == {"title", "labels", "body"}
    assert fields["labels"] == "bug"
    return fields


def _links(w: World, now: datetime = SLOT) -> tuple[list[Any], int]:
    with w.clock.frozen(now):
        links, more = w.health.draft_links(w.db_path, now.astimezone(UTC))
    return list(links), more


def test_M4_3_each_new_bug_gives_one_link_in_the_sunday_message(make: Make) -> None:
    w = make(SLOT)
    w.store_reading(reading(SLOT))
    old = w.sig("old", (ist(9, 9), "local", 1), (ist(12, 9), "local", 9))
    alpha = w.sig("alpha", (ist(12, 9), "local", 2))
    typed = w.screen(ist(13, 9), ist(14, 9), ist(15, 9))
    text = w.sunday()
    assert [label for label, _ in w.links] == [f"Draft issue {typed}", f"Draft issue {alpha}"], (
        f"M4.3: the new ones, most frequent first; {old} was in last week's message"
    )
    links, more = _links_before_sending(w)
    assert ([(d.label, d.url) for d in links], more) == (w.links, 0)
    assert [d.key for d in links] == [typed, alpha]
    assert text.startswith(w.cost_text() + "\n\nHealth: ")
    assert "have no link" not in text
    assert w.gh.calls == [], "M4.3: the message never goes to GitHub"

    # Next Sunday: the same bugs go on, and their links were given already.
    w.fill(SLOT, ist(24, 21, 30))
    w.must("UPDATE error_signatures SET count = count + 9")
    w.screen(ist(20, 9))
    w.sunday(ist(24, 21, 30))
    assert w.links == [], "M4.3: one link per bug, in one message"


def _links_before_sending(w: World) -> tuple[list[Any], int]:
    """`draft_links` as it was before this Sunday's run was stored."""
    w.must("DELETE FROM runs WHERE kind = 'cost_weekly' AND started_at >= ?", _ms(SLOT))
    return _links(w)


def test_M4_3_the_link_is_a_prefilled_issue_of_codes_counts_times_and_releases(
    make: Make,
) -> None:
    w = make(SLOT)
    w.boot(ist(14, 8), "rel-two")
    alpha = w.sig(
        "alpha",
        (ist(12, 9, 5, 17), "rel-one", 41),
        (ist(16, 23, 40), "rel-two", 2),
        area="app.yy",
        line=317,
    )
    typed = w.screen(ist(13, 9, 6), ist(15, 9, 7))
    by_key = {d.key: _fields(d.url) for d in _links(w)[0]}
    assert set(by_key) == {alpha, typed}

    server = by_key[alpha]
    assert server["title"] == f"Bug {alpha}: ValueError in app.zz_probe.alpha"
    for part in ("ValueError", "app.zz_probe.alpha", "app.yy", "rel-one", "rel-two"):
        assert part in server["body"], f"M4.3: the body names {part}"
    for number in ("317", "43"):
        assert re.search(rf"\b{number}\b", server["body"]), f"M4.3: the body has {number}"
    for stamp in ("2027-01-12[T ]03:35(?!:)", "2027-01-16[T ]18:10(?!:)"):
        assert re.search(stamp, server["body"]), f"M4.3: times are UTC, to the minute: {stamp}"

    screen = by_key[typed]
    assert screen["title"] == f"Bug {typed}: TypeError on the kitchen screen"
    for part in ("TypeError", "kitchen screen", "local", "rel-two"):
        assert part in screen["body"]
    for stamp in ("2027-01-13[T ]03:36(?!:)", "2027-01-15[T ]03:37(?!:)"):
        assert re.search(stamp, screen["body"])
    for fields in by_key.values():
        assert re.search(r"\btest\b", fields["body"], re.IGNORECASE), "M4.3: a failing-test idea"


def test_M4_3_no_link_when_an_issue_open_or_closed_has_the_bug(make: Make) -> None:
    w = make(SLOT)
    keys = [w.sig(name, (ist(12, 9), "local", 1)) for name in ("a", "b", "c", "d")]
    w.store_reading(
        reading(
            SLOT,
            open=[open_issue(5, keys[0]), open_issue(6, None)],
            closed=[
                closed_issue(7, keys[1], ist(13)),
                closed_issue(8, keys[2], ist(13), accepted=True),
            ],
        )
    )
    assert [d.key for d in _links(w)[0]] == [keys[3]]
    with w.conn() as conn:
        drafts = w.bugs.drafts(conn, None, SLOT.astimezone(UTC))
        assert {d.key for d in drafts} == set(keys), "M4.3: with no reading, none is known"


@pytest.mark.parametrize("read", [None, "absent"])
def test_M4_3_links_go_out_when_github_was_not_read(make: Make, read: Any) -> None:
    w = make(SLOT)
    if read is None:
        w.store_reading(None)
    alpha = w.sig("alpha", (ist(12, 9), "local", 1))
    w.sunday()
    assert [label for label, _ in w.links] == [f"Draft issue {alpha}"]


def test_M4_3_before_any_sunday_message_every_bug_is_new(make: Make) -> None:
    w = make(SLOT)
    w.must("DELETE FROM runs WHERE kind = 'cost_weekly'")
    key = w.sig("alpha", (ist(5, 9), "local", 1))
    assert [d.key for d in _links(w)[0]] == [key]


def test_M4_3_an_error_from_just_before_the_message_gets_its_link(make: Make) -> None:
    w = make(SLOT)
    w.store_reading(reading(SLOT))
    with w.clock.frozen(SLOT - timedelta(seconds=5)):
        w.errors.capture(M3.M3Failure(), "app.zz")  # not flushed: still in memory
    assert w.stream() == []
    text = w.sunday()
    (bug,) = w.stream()
    assert [label for label, _ in w.links] == [f"Draft issue {bug.key}"]
    assert "Bugs: 1 new, " in text


def test_M4_3_at_most_8_links_and_the_message_says_how_many_are_left(make: Make) -> None:
    w = make(SLOT)
    w.store_reading(reading(SLOT))
    keys = [w.sig(f"f{n}", (ist(12, 9), "local", n)) for n in range(1, 9)]
    links, more = _links(w)
    assert ([d.key for d in links], more) == (keys[::-1], 0)
    keys += [w.sig(f"f{n}", (ist(12, 10), "local", n)) for n in (9, 10)]
    links, more = _links(w)
    assert ([d.key for d in links], more) == (keys[:1:-1], 2)

    for n in range(300):  # a message that would be too long
        w.open_alert(f"capture_gap:acct-{n:03d}")
    text = w.sunday()
    assert len(w.links) == 8
    assert text.splitlines()[-1] == "2 more new bugs have no link. Ask Claude to file them."
    assert len(text) <= 4000


def test_M4_3_exactly_one_bug_without_a_link_has_its_own_line(make: Make) -> None:
    w = make(SLOT)
    w.store_reading(reading(SLOT))
    for n in range(1, 10):
        w.sig(f"f{n}", (ist(12, 9), "local", n))
    text = w.sunday()
    assert len(w.links) == 8
    assert text.splitlines()[-1] == "1 more new bug has no link. Ask Claude to file it."


def test_M4_3_very_long_names_still_make_a_whole_link(make: Make) -> None:
    w = make(SLOT)
    ascii_key = w.sig("f" * 300, (ist(12, 9), "r" * 80, 2), type_="E" * 300, area="route:/" * 40)
    wide_key = w.sig("\u00fc" * 90, (ist(12, 9), "local", 1), type_="\u0b85" * 90)
    links, _ = _links(w)
    assert [d.key for d in links] == [ascii_key, wide_key]
    for draft in links:
        fields = _fields(draft.url)
        assert fields["title"].startswith(f"Bug {draft.key}: ")
        assert "\ufffd" not in fields["title"] + fields["body"]


def test_M4_3_nothing_new_sends_the_plain_message(make: Make) -> None:
    w = make(SLOT)
    w.store_reading(reading(SLOT))
    assert w.sunday() == f"{w.cost_text()}\n\nHealth: running fine\n{M3.CLEAN_DAYS}"
    assert w.links == []


LINKS_FAILED = "The Draft issue links failed. Ask Claude to file the new bugs."


@pytest.mark.parametrize("long", [False, True])
def test_M4_3_links_that_cannot_be_built_do_not_stop_the_message(
    make: Make, monkeypatch: pytest.MonkeyPatch, long: bool
) -> None:
    w = make(SLOT)
    w.store_reading(reading(SLOT))
    w.sig("alpha", (ist(12, 9), "local", 1))

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise M3.M3Failure

    with monkeypatch.context() as mp:
        mp.setattr(w.health, "draft_links", broken)
        if long:  # a message that would be too long
            for n in range(300):
                w.open_alert(f"capture_gap:acct-{n:03d}")
        text = w.sunday()
        assert w.links == []
        assert text.startswith(w.cost_text() + "\n\nHealth: running fine")
        assert "Bugs: 1 new, 0 still happening, 0 regressions, 0 open." in text
        assert text.splitlines()[-1] == LINKS_FAILED
        assert MARKER not in text and len(text) <= 4000

    # It counts as sent: not sent again, and the next message has only newer bugs.
    runs = w.rows(
        "SELECT outcome FROM runs WHERE kind = 'cost_weekly' AND started_at >= ?", _ms(SLOT)
    )
    assert runs == [{"outcome": "sent"}]
    client = M3.FakeTelegram()
    send_due = M3._import("app.cost_line").send_due
    with w.clock.frozen(SLOT + 5 * MINUTE):
        assert asyncio.run(send_due(w.db_path, client, w.users())) == 0
    assert client.sends == []
    assert _links(w, SLOT + 6 * DAY) == ([], 0)


@pytest.mark.parametrize("new", [0, 1])
def test_M4_3_links_that_worked_say_nothing_about_failing(make: Make, new: int) -> None:
    w = make(SLOT)
    w.store_reading(reading(SLOT))
    for _ in range(new):
        w.sig("alpha", (ist(12, 9), "local", 1))
    assert "Ask Claude" not in w.sunday().replace(w.cost_text(), "")


def test_M4_3_no_household_text_or_id_reaches_a_link_a_row_or_the_message(make: Make) -> None:
    w = make(SLOT)
    w.sql("DELETE FROM health_days WHERE date = '2027-01-17'")
    w.screen(SLOT - HOUR, message=f"TypeError: {MARKER}")
    w.error("app.zz", SLOT - HOUR)  # its text is the marker
    w.gh.open = [issue(12, f"{MARKER} in the title", created=SLOT - 40 * DAY)]
    w.alert_job(SLOT)
    said = w.sunday() + json.dumps(w.links) + json.dumps(w.day_row("2027-01-17"))
    assert len(w.links) == 2 and "bug_old" in said
    for private in (MARKER, str(M3.K_CHAT), str(M3.W_CHAT), str(M3.W_USER)):
        assert private not in said


# ------------------------------------------------------------------ M4.3 the Telegram buttons

LINKS = [("Draft issue aaaaaaaa", "https://github.com/x?title=a"),
         ("Draft issue bbbbbbbb", "https://github.com/x?title=b")]  # fmt: skip


class Bot:
    """Answers python-telegram-bot below its HTTP library, and records each message.

    `refuse(has_buttons)` is None (sent), "bad_request" or "timed_out".
    """

    def __init__(self, mp: pytest.MonkeyPatch, refuse: Callable[[bool], str | None]) -> None:
        from telegram.error import TimedOut
        from telegram.request import HTTPXRequest

        self.sent: list[tuple[int, str, list[list[tuple[str, str]]]]] = []

        async def do_request(
            request: Any, url: str, method: str, request_data: Any = None, *a: Any, **kw: Any
        ) -> tuple[int, bytes]:
            name = url.rsplit("/", 1)[-1]
            if name == "getMe":
                me = {"id": 1, "is_bot": True, "first_name": "synthetic", "username": "x_bot"}
                return 200, json.dumps({"ok": True, "result": me}).encode()
            assert name == "sendMessage", f"M4.3: an unexpected Telegram call: {name}"
            sent = request_data.parameters
            markup = sent.get("reply_markup") or {}
            markup = json.loads(markup) if isinstance(markup, str) else markup
            rows = [[(b["text"], b["url"]) for b in r] for r in markup.get("inline_keyboard", [])]
            self.sent.append((int(sent["chat_id"]), sent["text"], rows))
            outcome = refuse(bool(rows))
            if outcome == "timed_out":
                raise TimedOut
            if outcome == "bad_request":
                refusal = {"ok": False, "error_code": 400, "description": "Bad Request: synthetic"}
                return 400, json.dumps(refusal).encode()
            chat = {"id": int(sent["chat_id"]), "type": "private"}
            result = {"message_id": 1, "date": 1, "chat": chat, "text": sent["text"]}
            return 200, json.dumps({"ok": True, "result": result}).encode()

        mp.setattr(HTTPXRequest, "do_request", do_request)

    def send_links(self) -> None:
        client = M3._import("app.bot.telegram").PTBClient("1:" + "synthetic")
        if not hasattr(client, "send_links"):
            pytest.fail("M4.3: PTBClient has no send_links (tech-design 8.1)")
        asyncio.run(client.send_links(5, "Synthetic text", LINKS))


def test_M4_3_send_links_makes_one_url_button_per_row(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = Bot(monkeypatch, lambda buttons: None)
    bot.send_links()
    assert bot.sent == [(5, "Synthetic text", [[LINKS[0]], [LINKS[1]]])]


def test_M4_3_buttons_telegram_refuses_do_not_lose_the_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = Bot(monkeypatch, lambda buttons: "bad_request" if buttons else None)
    bot.send_links()
    assert [(chat, text, bool(rows)) for chat, text, rows in bot.sent] == [
        (5, "Synthetic text", True),
        (5, "Synthetic text", False),
    ]


def test_M4_3_a_send_that_timed_out_is_not_sent_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    from telegram.error import TimedOut

    bot = Bot(monkeypatch, lambda buttons: "timed_out")
    with pytest.raises(TimedOut):  # so send_due counts it as failed
        bot.send_links()
    assert len(bot.sent) == 1


# =========================================================================== M4.4 GitHub


def _instants(read: dict[str, Any]) -> dict[str, Any]:
    """A reading with its times as datetimes and its lists in a fixed order."""

    def fix(value: Any, name: str = "") -> Any:
        if isinstance(value, dict):
            return {k: fix(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return sorted((fix(v) for v in value), key=repr)
        return _parse(value) if value and (name == "at" or name.endswith("_at")) else value

    return fix(json.loads(json.dumps(read)))


CLASS_NAME = r"[A-Z][A-Za-z]{2,40}"


def _pair(github: ModuleType, now: datetime = NOW) -> tuple[dict[str, Any] | None, str | None]:
    """`github.read`: the reading and None, or None and a short code."""
    found = github.read(now.astimezone(UTC))
    assert isinstance(found, tuple) and len(found) == 2, (
        f"M4.4: read returns (reading, failure code), tech-design 11.7; got {type(found)}"
    )
    read, failure = found
    assert (read is None) != (failure is None), "M4.4: a reading or a code, never both"
    if failure is not None:
        # M3Failure, raised by these tests, is the one class name here with a digit in it.
        codes = rf"http_\d{{3}}|too_big|too_slow|M3Failure|{CLASS_NAME}"
        assert re.fullmatch(codes, failure), failure
    return read, failure


def _read(w: World, now: datetime = NOW) -> dict[str, Any] | None:
    with w.clock.frozen(now):
        return _pair(w.github, now)[0]


def test_M4_4_a_quiet_repo_is_read_in_four_requests(make: Make) -> None:
    w = make()
    read = _read(w)
    assert read is not None and _instants(read) == _instants(reading())
    assert len(w.gh.calls) == 4


def test_M4_4_red_is_the_newest_finished_run_of_each_workflow(make: Make) -> None:
    w = make()
    at = NOW - HOUR
    w.gh.runs = [  # newest first, as GitHub gives them
        run("ci", 40, None, at=at),  # still running: passed over
        run("ci", 39, "cancelled", at=at - HOUR),
        run("ci", 38, "skipped", at=at - 2 * HOUR),
        run("ci", 37, "success", at=at - 2 * HOUR, event="pull_request"),  # a stranger's branch
        run("kitchen-e2e", 36, "failure", at=at - 2 * HOUR, event="pull_request_target"),
        run("ci", 35, "failure", at=at - 3 * HOUR),
        run("kitchen-e2e", 34, "success", at=at - 3 * HOUR),
        run("kitchen-e2e", 33, "failure", at=at - 4 * HOUR),  # fixed since
        run("ci", 32, "success", at=at - 5 * HOUR),
        run("hardening", 31, "timed_out", at=at - DAY, event="schedule"),
        run("evals", 30, "startup_failure", at=at - DAY, event="workflow_dispatch"),
        run(f"Odd_{MARKER}", 29, "failure", at=at - DAY),
        run("only-running", 28, None, at=at - DAY),
    ]
    read = _read(w)
    assert read is not None
    assert sorted(read["red"]) == ["ci", "evals", "hardening", "other"]
    assert MARKER not in json.dumps(read), "M4.4: no text is kept"


Runs = tuple[tuple[str, str], ...]  # (conclusion, event), newest first
FAILED_RUN, PASSED, CANCELLED = (
    ("failure", "schedule"), ("success", "schedule"), ("cancelled", "workflow_dispatch")
)  # fmt: skip
FORK_FAILED, FORK_PASSED = ("failure", "pull_request"), ("success", "pull_request_target")


@pytest.mark.parametrize(
    ("last", "listed", "want"),
    [
        ((FAILED_RUN,), 0, ["hardening"]),  # not among the 30
        ((FAILED_RUN, PASSED), 2, ["hardening"]),
        ((PASSED, FAILED_RUN), 2, []),  # fixed since
        ((PASSED, FAILED_RUN), 1, []),  # the older one comes after the 30
        ((CANCELLED, FAILED_RUN), 0, ["hardening"]),  # passed over, for the next of the five
        ((CANCELLED, FAILED_RUN), 1, ["hardening"]),
        ((CANCELLED, PASSED, FAILED_RUN), 0, []),
        ((CANCELLED,), 0, []),
        ((FORK_FAILED, PASSED), 0, []),  # a stranger's branch called main
        ((FORK_PASSED, FAILED_RUN), 0, ["hardening"]),
        ((FORK_FAILED,), 0, []),
    ],
)
def test_M4_4_the_last_hardening_runs_count_after_the_30(
    make: Make, last: Runs, listed: int, want: list[str]
) -> None:
    w = make()
    w.gh.hardening = [
        run("hardening", 60 - n, conclusion, at=NOW - (n + 1) * DAY, event=event)
        for n, (conclusion, event) in enumerate(last)
    ]
    w.gh.runs += w.gh.hardening[:listed]  # the 30 are the newest, so they hold the newest first
    read = _read(w)
    assert read is not None and read["red"] == want


def test_M4_4_the_hardening_time_is_the_newest_run_that_counts(make: Make) -> None:
    w = make()
    strangers = [
        run("hardening", 60 - n, at=NOW - (n + 1) * HOUR, event=event)
        for n, event in enumerate(("pull_request", "pull_request_target", "issue_comment"))
    ]
    w.gh.hardening = [
        *strangers,
        run("hardening", 50, at=NOW - 6 * DAY, event="workflow_dispatch"),
        run("hardening", 49, at=NOW - 36 * DAY, event="schedule"),
    ]
    read = _read(w)
    assert read is not None and _parse(read["hardening_at"]) == NOW - 6 * DAY
    w.gh.hardening = strangers
    read = _read(w)
    assert read is not None and read["hardening_at"] is None


def test_M4_4_reruns_are_runs_that_passed_after_a_failed_attempt(make: Make) -> None:
    w = make()
    fresh, edge = NOW - 5 * HOUR, NOW - 48 * HOUR
    w.gh.runs = [
        run("ci", 50, at=fresh, attempt=2),
        run("ci", 49, at=fresh, attempt=3),
        run("ci", 48, at=fresh, attempt=2),
        run("ci", 47, at=fresh),
        run("ci", 46, "failure", at=fresh, attempt=2),
        run("ci", 45, at=edge + MINUTE, attempt=2),
        run("ci", 44, at=edge - MINUTE, attempt=2),
        run("ci", 43, at=fresh, attempt=2, event="pull_request"),
    ]
    w.gh.attempts = {
        (50, 1): "failure",
        (49, 2): "timed_out",
        (48, 1): "cancelled",  # not a failed attempt
        (45, 1): "startup_failure",
    }
    read = _read(w)
    assert read is not None
    assert _instants(read)["reruns"] == [
        {"id": 45, "at": edge + MINUTE},
        {"id": 49, "at": fresh},
        {"id": 50, "at": fresh},
    ]


def test_M4_4_at_most_9_requests(make: Make) -> None:
    w = make()
    w.gh.runs = [run("ci", n, attempt=2) for n in range(60, 40, -1)]
    w.gh.attempts = {(n, 1): "failure" for n in range(41, 61)}
    read = _read(w)
    assert read is not None and len(read["reruns"]) == 5
    assert len(w.gh.calls) == 9


def test_M4_4_bug_issues_keep_only_numbers_times_and_keys(make: Make) -> None:
    w = make()
    a, b = "1a2b3c4d", "0f0f0f0f"
    day = [NOW - n * DAY for n in range(9)]
    w.gh.open = [
        issue(11, f"Bug {a}: ValueError in app.x.y", created=day[8]),
        issue(12, f"{MARKER} without a key", created=day[7]),
        issue(13, f"Again: Bug {a}", created=day[6]),  # the key counts only at the start
        issue(14, f"Bug {b}: a pull request", created=day[5], pull=True),
        issue(15, "Bug zzzzzzzz: not a key", created=day[4]),
    ]
    w.gh.closed = [
        issue(21, f"Bug {b}: x", created=day[8], closed=day[1], reason="completed"),
        issue(22, f"Bug {a}: x", created=day[8], closed=day[2], reason="not_planned"),
        issue(23, f"Bug {a}: x", created=day[8], closed=day[3], reason="duplicate"),  # left out
        issue(26, f"Bug {b}: x", created=day[8], closed=day[0], reason="duplicate"),  # the newest
        issue(24, "no key", created=day[8], closed=day[3], reason="completed"),
        issue(25, f"Bug {b}: x", created=day[8], closed=day[3], pull=True),
    ]
    w.gh.hardening = []
    read = _read(w)
    assert read is not None
    assert _instants(read) == _instants(
        {
            "red": [],
            "reruns": [],
            "open": [
                open_issue(11, a, day[8]),
                open_issue(12, None, day[7]),
                open_issue(13, None, day[6]),
                open_issue(15, None, day[4]),
            ],
            "closed": [
                closed_issue(21, b, day[1]),
                closed_issue(22, a, day[2], accepted=True),
            ],
            "hardening_at": None,
        }
    )
    assert MARKER not in json.dumps(read)


FAILING = {
    "runs": "/actions/runs?",
    "attempt": "/attempts/",
    "open_issues": "state=open",
    "closed_issues": "state=closed",
    "hardening": "/hardening.yml/",
}


def _broken(w: World, part: str, how: str) -> None:
    w.gh.runs.insert(0, run("ci", 9, attempt=2))
    w.gh.attempts = {(9, 1): "failure"}

    def answer(path: str) -> Any:
        if part not in path:
            return w.gh.route(path)
        if how == "error":
            raise w.github.GitHubError(MARKER)
        if how == "own_class":
            raise M3.M3Failure  # its text is the marker
        if how == "crash":
            raise TimeoutError(MARKER)
        return MARKER  # JSON, but not what it should be

    w.gh.answer = answer


@contextlib.contextmanager
def _captured(w: World) -> Iterator[None]:
    """The app's error store listening; nothing may be stored inside the block."""
    logger = logging.getLogger("app")
    before, level = list(logger.handlers), logger.level
    logger.handlers[:] = []
    try:
        w.errors.install()
        yield
        assert w.errors.flush(w.db_path) == 0, "M4.4: a failed read is never a bug itself"
    finally:
        logger.handlers[:] = before
        logger.setLevel(level)


# The code each way of failing gives; None: the contract doesn't fix which class it is.
FAILURES = {
    "error": ("GitHubError",),
    "own_class": ("M3Failure",),
    "crash": ("TimeoutError", "too_slow"),
    "nonsense": None,
}


@pytest.mark.parametrize("how", list(FAILURES))
@pytest.mark.parametrize("part", list(FAILING))
def test_M4_4_any_request_that_fails_is_a_failed_read_and_no_error(
    make: Make, part: str, how: str
) -> None:
    w = make()
    _broken(w, FAILING[part], how)
    with _captured(w):
        read, failure = _pair(w.github)
    codes = FAILURES[how]
    assert read is None and failure is not None
    assert failure in codes if codes else re.fullmatch(CLASS_NAME, failure), failure
    assert any(FAILING[part] in path for path in w.gh.calls)


@pytest.mark.parametrize(
    ("fly", "dry", "want"),
    [("ladle-test", None, True), ("ladle-test", "0", True), ("ladle-test", "1", False),
     (None, None, False)],
)  # fmt: skip
def test_M4_4_github_is_read_only_on_fly_and_never_in_a_dry_run(
    make: Make, fly: str | None, dry: str | None, want: bool
) -> None:
    w = make()
    for name, value in (("FLY_APP_NAME", fly), ("LADLE_DRY_RUN", dry)):
        if value is None:
            w.mp.delenv(name, raising=False)
        else:
            w.mp.setenv(name, value)
    assert w.github.enabled() is want
    w.alert_job(NOW)
    assert bool(w.gh.calls) is want
    row = w.day_row()
    assert ("github" in row["vitals"]) is want
    assert "github_error" not in row["vitals"], "M4.4: only after a failed read"
    assert not [f for f in row["findings"] if f["check"] in ("github", "check_failed")]


def test_M4_4_the_daily_run_reads_github_once_a_day_and_stores_it(make: Make) -> None:
    w = make()
    w.gh.runs = [run("ci", 9, "failure")]
    files = _open_files(w)

    def probe() -> None:
        assert _open_files(w) == files, "M4.4: no database connection is open during the read"
        with contextlib.closing(sqlite3.connect(w.db_path, timeout=0)) as conn:
            conn.execute("BEGIN IMMEDIATE")  # raises if the app holds the write lock
            conn.rollback()

    w.gh.probe = probe
    w.alert_job(NOW)
    row = w.day_row()
    assert _instants(row["vitals"]["github"]) == _instants(reading(red=["ci"]))
    assert "github_error" not in row["vitals"], "M4.4: only after a failed read"
    assert row["findings"] == [
        {"check": "github", "code": "main_red", "level": ACT, "mark": None,
         "params": {"name": "ci"}}
    ]  # fmt: skip
    assert row["verdict"] == "ok", "M4.4: a red run isn't Ladle not working"
    calls = len(w.gh.calls)
    w.fill(NOW, ist(15, 3, 15))
    w.gh.probe = lambda: None
    w.alert_job(ist(14, 3, 45))
    w.alert_job(ist(14, 20))
    assert len(w.gh.calls) == calls, "M4.4: once a day"
    w.fill(ist(15, 3, 15), ist(15, 3, 31))
    w.alert_job(ist(15, 3, 31))
    assert len(w.gh.calls) == 2 * calls


def _open_files(w: World) -> int:
    count = 0
    for name in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):
            count += os.readlink(f"/proc/self/fd/{name}").startswith(str(w.db_path))
    return count


def test_M4_4_a_day_that_could_not_be_stored_does_not_read_again(make: Make) -> None:
    w = make()
    w.run_ddl(
        "CREATE TRIGGER m4_full BEFORE INSERT ON health_days"
        " BEGIN SELECT RAISE(ABORT, 'synthetic'); END"
    )
    w.alert_job(NOW)
    calls = len(w.gh.calls)
    assert calls and "2027-01-14" not in w.day_rows()
    w.run_ddl("DROP TRIGGER m4_full")
    w.fill(NOW, ist(14, 3, 45))
    w.sql("DELETE FROM health_days WHERE date = '2027-01-14'")  # the fill's own row
    w.alert_job(ist(14, 3, 45))
    w.day_row()
    assert len(w.gh.calls) == calls, "M4.4: at most once per IST date"


def test_M4_4_a_failed_read_blocks_no_job_and_no_message(make: Make) -> None:
    w = make(SLOT)
    w.sql("DELETE FROM health_days WHERE date = '2027-01-17'")
    w.must("DELETE FROM events WHERE type = 'heartbeat'")  # a real alert condition
    _broken(w, "/actions/runs?", "own_class")
    with _captured(w):
        w.alert_job(SLOT)
    row = w.day_row("2027-01-17")
    assert row["vitals"]["github"] is None
    assert row["vitals"]["github_error"] == "M3Failure", "M4.4: why it failed, by code"
    assert MARKER not in json.dumps(row), "M4.4: never the failure's text"
    assert {"check": "github", "code": "github_unread", "level": REC, "mark": None,
            "params": {}} in row["findings"]  # fmt: skip
    assert w.open_kinds() == {"kitchen_never"}, "M4.4: the alerts went on"
    lines = w.sunday().splitlines()
    assert any(line.startswith("- GitHub not read") for line in lines)
    assert "Bugs: 0 new, 0 still happening, 0 regressions, GitHub not read." in lines


Stored = Callable[[World], Any]


def _has(**parts: Any) -> Stored:
    return lambda w: w.store_reading(reading(w.now, **parts))


def _rerun(number: int, at: datetime) -> dict[str, Any]:
    return {"id": number, "at": _z(at)}


def _two_days_of_reruns(w: World) -> None:
    first, second = _rerun(1, ist(11, 12)), _rerun(2, ist(12, 1))
    w.store_reading(reading(reruns=[first, second]), "2027-01-12")
    w.store_reading(reading(reruns=[second, _rerun(3, ist(13, 1))]), "2027-01-13")


def test_M4_4_a_rerun_later_on_the_sunday_before_is_in_the_next_message(make: Make) -> None:
    w = make(SLOT)
    known, late = _rerun(1, ist(10, 2)), _rerun(2, ist(10, 12))
    w.store_reading(reading(LAST_SLOT, reruns=[known]), "2027-01-10")  # last message's reading
    w.store_reading(reading(SLOT, reruns=[known, late]), "2027-01-11")
    w.store_reading(reading(SLOT, reruns=[late, _rerun(3, ist(11, 12))]), "2027-01-12")
    w.store_reading(reading(SLOT))
    assert w.of("github", WEEK) == [("main_rerun", REC, None, {"n": 2})]


def test_M4_4_reruns_count_from_the_last_good_reading_when_last_sundays_failed(make: Make) -> None:
    w = make(SLOT)
    known, late = _rerun(1, ist(9, 2)), _rerun(2, ist(9, 12))
    w.store_reading(reading(LAST_SLOT, reruns=[known]), "2027-01-09")
    w.store_reading(None, "2027-01-10")
    w.store_reading(reading(SLOT, reruns=[known, late]), "2027-01-11")
    w.store_reading(reading(SLOT))
    assert w.of("github", WEEK) == [("main_rerun", REC, None, {"n": 1})]


OPEN_LONG = [
    open_issue(31, None, NOW - 41 * DAY - HOUR),
    open_issue(32, "1a2b3c4d", NOW - 31 * DAY),
    open_issue(33, None, NOW - 29 * DAY),
]
UNREAD = ("github_unread", REC, None, {})

GITHUB: dict[str, tuple[Stored, timedelta, list[Any]]] = {
    "nothing_wrong": (_has(), DAY, []),
    "no_reading": (lambda w: None, DAY, []),
    "read_failed": (lambda w: w.store_reading(None), DAY, [UNREAD]),
    "two_red": (
        _has(red=["ci", "hardening"]),
        DAY,
        [("main_red", ACT, None, {"name": n}) for n in ("ci", "hardening")],
    ),
    "rerun_in_the_window": (
        _has(reruns=[_rerun(1, NOW - 23 * HOUR), _rerun(2, NOW - 25 * HOUR)]),
        DAY,
        [("main_rerun", REC, None, {"n": 1})],
    ),
    "reruns_before_the_window": (_has(reruns=[_rerun(2, NOW - 25 * HOUR)]), DAY, []),
    "reruns_of_the_week_each_once": (
        _two_days_of_reruns,
        WEEK,
        [("main_rerun", REC, None, {"n": 3})],
    ),
    "bugs_open_over_30_days": (
        _has(open=OPEN_LONG),
        DAY,
        [("bug_old", ACT, None, {"n": 2, "issue": 31, "days": 41})],
    ),
    "bugs_open_under_30_days": (_has(open=OPEN_LONG[2:]), DAY, []),
    "hardening_36_days_ago": (
        _has(hardening_at=_z(NOW - 36 * DAY - HOUR)),
        DAY,
        [("hardening_old", ACT, None, {"days": 36})],
    ),
    "hardening_34_days_ago": (_has(hardening_at=_z(NOW - 34 * DAY - HOUR)), DAY, []),
    "hardening_never": (
        _has(hardening_at=None),
        DAY,
        [("hardening_old", ACT, None, {"days": None})],
    ),
}


@pytest.mark.parametrize("name", list(GITHUB))
def test_M4_4_what_the_reading_says_is_a_finding(make: Make, name: str) -> None:
    setup, window, want = GITHUB[name]
    w = make()
    setup(w)
    assert w.of("github", window) == want, f"M4.4 {name}"
    assert w.gh.calls == [], "M4.4: checking what is stored reads nothing"


@pytest.mark.parametrize(("now", "want"), [(ist(14, 3, 29), []), (ist(14, 3, 31), [UNREAD])])
def test_M4_4_a_reading_over_48_hours_old_counts_as_failed(
    make: Make, now: datetime, want: list[Any]
) -> None:
    w = make(now)
    w.must("DELETE FROM health_days WHERE date > '2027-01-12'")  # stored on the 12th at 03:30:20
    w.store_reading(reading())
    assert w.of("github", WEEK) == want


def test_M4_4_the_closing_line_counts_bugs_regressions_and_open_issues(make: Make) -> None:
    w = make(SLOT)
    w.boot(ist(13, 10), "r1")
    w.boot(ist(17, 10), "r2")
    w.sig("alpha", (ist(17, 11), "r2", 3))  # a regression that goes on
    w.sig("beta", (ist(13, 11), "r1", 3))  # one that is over
    gamma = w.sig("gamma", (ist(5, 9), "local", 1), (ist(15, 12), "r1", 1))  # a returned bug
    w.store_reading(
        reading(
            SLOT,
            open=[open_issue(31, None, SLOT - 12 * DAY - HOUR), open_issue(32, None, SLOT - DAY)],
            closed=[closed_issue(30, gamma, ist(12))],
        )
    )
    codes = [code for code, *_ in w.of("regressions", WEEK)]
    assert sorted(codes) == ["bug_returned", "regression", "regression_over"]
    assert "Bugs: 2 new, 1 still happening, 3 regressions, 2 open, the oldest 12 days." in (
        w.section()
    )


@pytest.mark.parametrize(
    ("stored", "end"),
    [
        (_has(), ", 0 open."),
        (lambda w: w.store_reading(None), ", GitHub not read."),
        (lambda w: w.mp.delenv("FLY_APP_NAME"), "."),
    ],
    ids=["none_open", "failed", "off"],
)
def test_M4_4_the_closing_line_without_open_bugs(make: Make, stored: Stored, end: str) -> None:
    w = make(SLOT)
    stored(w)
    w.slot("alerts", ist(15, 12), "missed")  # so that the lists are shown at all
    assert f"Bugs: 0 new, 0 still happening, 0 regressions{end}" in w.section()


# ------------------------------------------------------------------ M4.4 the one real request


@dataclass
class Sent:
    method: str
    url: str
    headers: dict[str, str]
    body: bytes
    timeouts: list[Any]


class Wire:
    """Answers HTTPS requests below http.client and httpx, and records them."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        import httpx

        self.sent: list[Sent] = []
        self.status, self.body = 200, b'{"synthetic": [1]}'
        self.headers = {"Content-Type": "application/json"}
        self.down = False
        self.length = True  # whether the answer says its length
        self.waited: Callable[[int], None] = lambda size: None  # called with each part's size
        wire = self

        class Answer(io.BytesIO):
            """The bytes of one answer; the body takes `waited` time."""

            def read(self, size: int | None = -1, /) -> bytes:
                data = super().read(size)
                wire.waited(len(data))
                return data

            def read1(self, size: int | None = -1, /) -> bytes:
                return self.read(size)

            def readinto(self, buffer: Any, /) -> int:
                got = super().readinto(buffer)
                wire.waited(got)
                return got

        class Parts(httpx.SyncByteStream):
            def __iter__(self) -> Iterator[bytes]:
                for at in range(0, len(wire.body), 10_000):
                    part = wire.body[at : at + 10_000]
                    wire.waited(len(part))
                    yield part

        class Socket:
            def __init__(self, conn: Any) -> None:
                self.conn, self.data = conn, b""

            def sendall(self, data: bytes) -> None:
                self.data += data

            def makefile(self, *args: Any, **kwargs: Any) -> Answer:
                head, _, body = self.data.partition(b"\r\n\r\n")
                first, *lines = head.decode().split("\r\n")
                method, path, _ = first.split(" ")
                headers = {k.lower(): v for k, v in (ln.split(": ", 1) for ln in lines)}
                port = "" if self.conn.port == 443 else f":{self.conn.port}"
                url = f"https://{self.conn.host}{port}{path}"
                wire.sent.append(Sent(method, url, headers, body, [self.conn.timeout]))
                extra = "".join(f"{k}: {v}\r\n" for k, v in wire.headers.items())
                reply = f"HTTP/1.1 {wire.status} Synthetic\r\n{extra}"
                if wire.length:
                    reply += f"Content-Length: {len(wire.body)}\r\n"
                return Answer(reply.encode() + b"Connection: close\r\n\r\n" + wire.body)

            def close(self) -> None:
                pass

        def connect(conn: Any) -> None:
            if wire.down:
                raise ConnectionRefusedError("synthetic")
            conn.sock = Socket(conn)

        def handle(transport: Any, request: Any) -> Any:
            if wire.down:
                raise httpx.ConnectError("synthetic", request=request)
            timeouts = list(request.extensions.get("timeout", {}).values())
            headers = {k.lower(): v for k, v in request.headers.items()}
            wire.sent.append(
                Sent(request.method, str(request.url), headers, request.read(), timeouts)
            )
            said = {"Content-Length": str(len(wire.body))} if wire.length else {}
            return httpx.Response(wire.status, headers=wire.headers | said, stream=Parts())

        mp.setattr(http.client.HTTPSConnection, "connect", connect)
        mp.setattr(httpx.HTTPTransport, "handle_request", handle)


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
    return Wire(monkeypatch)


def test_M4_4_fetch_is_one_get_without_key_or_cookie(
    monkeypatch: pytest.MonkeyPatch, wire: Wire
) -> None:
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.setenv(name, "synthetic-value")
    wire.headers["Set-Cookie"] = "a=b"
    github = _need("app.github")
    path = f"{REPO}/issues?labels=bug&state=open"
    assert github.fetch(path) == {"synthetic": [1]}
    assert github.fetch(path) == {"synthetic": [1]}
    assert len(wire.sent) == 2
    for sent in wire.sent:
        assert (sent.method, sent.url, sent.body) == ("GET", f"https://api.github.com{path}", b"")
        assert not {"authorization", "cookie", "proxy-authorization"} & set(sent.headers)
        assert "synthetic-value" not in str(sent.headers)
        agent = sent.headers.get("user-agent", "")
        assert agent, "M4.4: GitHub refuses a request without a User-Agent"
        assert not re.search("@|kirushanth|marvindeepthought", agent, re.IGNORECASE)
        assert sent.timeouts and all(
            isinstance(t, int | float) and 0 < t <= 30 for t in sent.timeouts
        ), f"M4.4: every request has a time limit: {sent.timeouts}"


@pytest.mark.parametrize("status", [201, 204, 302, 403, 404, 429, 500])
def test_M4_4_anything_but_a_200_is_a_github_error(wire: Wire, status: int) -> None:
    github = _need("app.github")
    wire.status = status
    if status == 204:
        wire.body = b""
    if status == 302:
        wire.headers["Location"] = "https://elsewhere.invalid/"
    with pytest.raises(github.GitHubError):
        github.fetch(f"{REPO}/issues")
    assert len(wire.sent) == 1, "M4.4: one request, and no redirect to another host is followed"
    assert _pair(github) == (None, f"http_{status}")


def test_M4_4_an_answer_that_is_not_json_and_no_answer_are_github_errors(wire: Wire) -> None:
    github = _need("app.github")
    wire.body = b"<html>synthetic</html>"
    with pytest.raises(github.GitHubError):
        github.fetch(f"{REPO}/issues")
    assert re.fullmatch(CLASS_NAME, _pair(github)[1] or "")
    wire.down = True
    with pytest.raises(github.GitHubError):
        github.fetch(f"{REPO}/issues")
    assert re.fullmatch(CLASS_NAME, _pair(github)[1] or "")


@pytest.mark.parametrize("length", [True, False], ids=["with_length", "without_length"])
def test_M4_4_an_answer_over_1_mb_is_too_big(wire: Wire, length: bool) -> None:
    github = _need("app.github")
    wire.length = length
    wire.body = b'{"synthetic": [1]}'.ljust(1_000_000)
    assert github.fetch(f"{REPO}/issues") == {"synthetic": [1]}, "M4.4: 1 MB is still read"
    wire.body = b'{"synthetic": [1]}'.ljust(1024 * 1024 + 1)
    with pytest.raises(github.GitHubError):
        github.fetch(f"{REPO}/issues")
    assert _pair(github) == (None, "too_big")


class Stopwatch:
    """Python's monotonic clocks, moved by hand."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        self.passed = 0.0
        real, real_perf = time.monotonic, time.perf_counter
        mp.setattr(time, "monotonic", lambda: real() + self.passed)
        mp.setattr(time, "perf_counter", lambda: real_perf() + self.passed)


def test_M4_4_a_body_that_takes_over_10_seconds_is_too_slow(
    monkeypatch: pytest.MonkeyPatch, wire: Wire
) -> None:
    watch = Stopwatch(monkeypatch)

    def waited(size: int) -> None:
        watch.passed += size / 25_000  # 36 seconds for the whole body

    wire.waited = waited
    github = _need("app.github")
    wire.body = b'{"synthetic": [1]}'.ljust(900_000)
    assert _pair(github) == (None, "too_slow")
    assert len(wire.sent) == 1


def test_M4_4_a_whole_read_over_30_seconds_is_too_slow(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = Stopwatch(monkeypatch)
    w = make()

    def slow() -> None:
        watch.passed += 11

    w.gh.probe = slow  # each of the four requests is within its own limits
    assert _pair(w.github) == (None, "too_slow")


# =========================================================================== texts and runbook

TEXTS: dict[str, tuple[dict[str, Any], tuple[str, ...]]] = {
    "regression": ({"release": "rel-9", "key": "1a2b3c4d", "before": 1, "after": 6},
                   ("rel-9", "1a2b3c4d")),
    "regression_over": ({"release": "rel-9", "key": "1a2b3c4d", "before": 1, "after": 6},
                        ("rel-9", "1a2b3c4d")),
    "bug_returned": ({"key": "1a2b3c4d", "issue": 77, "release": "rel-9"},
                     ("1a2b3c4d", "77", "rel-9")),
    "main_red": ({"name": "kitchen-e2e"}, ("kitchen-e2e",)),
    "main_rerun": ({"n": 3}, ("3",)),
    "bug_old": ({"n": 2, "issue": 77, "days": 41}, ("2", "77", "41")),
    "hardening_old": ({"days": 36}, ("36",)),
    "github_unread": ({}, ("GitHub not read",)),
}  # fmt: skip


def _text(code: str, params: dict[str, Any]) -> str:
    health = M3._import("app.health")
    try:
        text = health.text(health.Finding("zz", code, ACT, None, params))
    except Exception as exc:
        pytest.fail(f"M4: health.text has no line for `{code}`: {exc!r}")
    assert text == text.strip() and "\n" not in text and len(text.split()) >= 5, text
    assert "None" not in text, text
    return str(text)


@pytest.mark.parametrize("code", NEW_CODES)
def test_M4_each_new_finding_has_a_text_and_a_runbook_line(code: str) -> None:
    params, parts = TEXTS[code]
    text = _text(code, params)
    for part in parts:
        assert part in text, f"M4: `{code}` names {part}: {text!r}"
    M3.test_M3_6_every_finding_and_new_alert_has_a_runbook_line(code)


def test_M4_2_a_rise_of_all_errors_together_and_a_missing_hardening_run_have_a_text() -> None:
    together = {"release": "rel-9", "key": None, "before": 0, "after": 4}
    for code in ("regression", "regression_over"):
        assert "rel-9" in _text(code, together)
    _text("hardening_old", {"days": None})


def test_M4_4_an_old_bug_asks_for_a_decision_and_a_failed_read_says_so() -> None:
    assert re.search(r"\bdeci(de|sion)\b", _text("bug_old", TEXTS["bug_old"][0]), re.IGNORECASE)
    assert _text("github_unread", {}).startswith("GitHub not read")


def test_M4_evaluate_and_the_links_only_read(make: Make) -> None:
    w = make(SLOT)
    w.boot(ist(17, 10), "r2")
    w.sig("alpha", (ist(17, 11), "r2", 3))
    w.store_reading(reading(SLOT, red=["ci"], open=OPEN_LONG))
    tables = [r["name"] for r in w.rows("SELECT name FROM sqlite_master WHERE type = 'table'")]

    def dump() -> dict[str, Any]:
        return {t: w.rows(f'SELECT * FROM "{t}"') for t in tables}  # noqa: S608

    before = dump()
    assert w.findings(WEEK) and _links(w)[0]
    assert dump() == before


def test_M4_4_a_red_run_or_an_old_bug_does_not_make_the_day_bad(make: Make) -> None:
    """A red run or an old bug needs him, but the day itself was fine."""
    w = make(SLOT)
    w.store_reading(reading(SLOT, red=["ci"], open=[open_issue(31, None, SLOT - 41 * DAY)]))
    lines = w.section()
    assert lines[:2] == ["Health: running fine", M3.CLEAN_DAYS]

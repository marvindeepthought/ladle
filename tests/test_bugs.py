"""Unit tests for the bug stream and the GitHub read (M4, tech-design 11.7)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from app import bugs, github, health

NOW = datetime(2027, 1, 14, 22, 1, tzinfo=UTC)


def _bug(name: str) -> bugs.Bug:
    return bugs.Bug("1a2b3c4d", "server", name, name, name, 7, NOW, NOW, 3, name, name)


@pytest.mark.parametrize("name", ["KeyError", "x" * 161, "é" * 161])
def test_a_long_name_never_makes_the_link_too_long(name: str) -> None:
    draft = bugs._draft(_bug(name))
    query = parse_qs(urlsplit(draft.url).query)
    assert len(draft.url) <= bugs.URL_MAX
    assert query["title"][0].startswith("Bug 1a2b3c4d: ") and query["labels"] == ["bug"]
    # The title must lead back to the bug when the issue is read again.
    assert github._issue({"number": 5, "title": query["title"][0]})["key"] == "1a2b3c4d"


def test_a_slow_github_stops_the_whole_read(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]
    calls: list[str] = []

    def slow(path: str) -> object:
        calls.append(path)
        clock[0] += github.FETCH_MAX_S
        return {"workflow_runs": []} if "runs" in path else []

    monkeypatch.setattr(github.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(github, "fetch", slow)
    assert github.read(NOW) is None
    assert clock[0] <= github.READ_MAX_S and len(calls) == 3


@pytest.mark.parametrize("failed", [False, True])
def test_a_second_daily_run_on_the_same_date_reuses_the_read(
    monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    reading = None if failed else {"red": []}
    calls: list[datetime] = []
    monkeypatch.setattr(health, "_github_read", None)
    monkeypatch.setattr(github, "read", lambda now: calls.append(now) or reading)
    assert [health._read_github(NOW) for _ in range(3)] == [reading] * 3
    assert len(calls) == 1


def test_only_github_py_names_the_host() -> None:
    app = Path(bugs.__file__).parent
    named = {p.name for p in app.rglob("*.py") if '"api.github.com"' in p.read_text("utf-8")}
    assert named == {"github.py"}

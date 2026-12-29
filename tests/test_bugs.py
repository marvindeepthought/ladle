"""Unit tests for the bug stream and the GitHub read (M4, tech-design 11.7)."""

from __future__ import annotations

import http.client
import json
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from app import bugs, db, errors, github, health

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
    assert github.read(NOW) == (None, "too_slow")
    assert clock[0] <= github.READ_MAX_S and len(calls) == 3


@pytest.mark.parametrize("failed", [False, True])
def test_a_second_daily_run_on_the_same_date_reuses_the_read(
    monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    reading = (None, "http_503") if failed else ({"red": []}, None)
    calls: list[datetime] = []
    monkeypatch.setattr(health, "_github_read", None)
    monkeypatch.setattr(github, "read", lambda now: calls.append(now) or reading)
    assert [health._read_github(NOW) for _ in range(3)] == [reading] * 3
    assert len(calls) == 1


def test_only_github_py_names_the_host() -> None:
    app = Path(bugs.__file__).parent
    named = {p.name for p in app.rglob("*.py") if '"api.github.com"' in p.read_text("utf-8")}
    assert named == {"github.py"}


def test_a_dripping_answer_is_cut_at_the_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    class Drip(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.05)
            except OSError:
                pass  # cut, as it should be

        def log_message(self, *args: object) -> None: ...

    server = HTTPServer(("127.0.0.1", 0), Drip)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def local(host: str, timeout: float, context: object) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)

    monkeypatch.setattr(github, "FETCH_MAX_S", 0.3)
    monkeypatch.setattr(github.http.client, "HTTPSConnection", local)
    start = time.monotonic()
    try:
        with pytest.raises(github.GitHubError):
            github.fetch("/x")
    finally:
        server.shutdown()
        server.server_close()
    assert time.monotonic() - start < 3


def _stamp(at: datetime) -> str:
    return at.isoformat(timespec="milliseconds")


@pytest.fixture
def path(tmp_path: Path) -> Path:
    file = tmp_path / "ladle.db"
    db.migrate(file)
    return file


def _reading(**parts: object) -> dict[str, object]:
    empty = {"red": [], "reruns": [], "open": [], "closed": []}
    return {**empty, "hardening_at": _stamp(NOW), **parts}


def _store_error(monkeypatch: pytest.MonkeyPatch, path: Path, at: datetime) -> None:
    monkeypatch.setattr(errors.clock, "now", lambda: at)
    errors.capture(ValueError(), "app.x")
    assert errors.flush(path) == 1


def test_what_happened_on_sunday_after_the_reading_is_in_the_next_message(
    monkeypatch: pytest.MonkeyPatch, path: Path
) -> None:
    sent = datetime(2027, 1, 17, 16, 0, tzinfo=UTC)  # Sunday 21:30 IST
    noon = sent - timedelta(hours=9)
    _store_error(monkeypatch, path, noon + timedelta(hours=1))
    with closing(db.connect(path)) as conn:
        (bug,) = bugs.stream(conn)
        closed = {"issue": 7, "closed_at": _stamp(noon), "key": bug.key, "accepted": False}
        later = _reading(reruns=[{"id": 1, "at": _stamp(noon)}], closed=[closed])
        for at, reading in (
            (sent - timedelta(hours=18), _reading()),
            (sent + timedelta(hours=6), later),
            (sent + timedelta(days=6, hours=6), _reading(closed=[closed])),
        ):
            conn.execute(
                "INSERT INTO health_days VALUES (?, 'ok', '[]', ?, ?)",
                (
                    at.date().isoformat() + at.strftime("%H"),
                    json.dumps({"github": reading}),
                    _stamp(at),
                ),
            )

    def found(now: datetime) -> set[str]:
        codes = {f.code for f in health.evaluate(path, now, now - health.WEEK)}
        return codes & {"bug_returned", "main_rerun"}

    assert found(sent) == set()
    assert found(sent + health.WEEK) == {"bug_returned", "main_rerun"}
    assert found(sent + 2 * health.WEEK) == set()  # said once

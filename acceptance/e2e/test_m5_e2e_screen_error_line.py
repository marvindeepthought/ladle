"""M5.3 (GitHub issue #139, E2E): the kitchen page's `client_error` carries the line of the
uncaught error in the page; the page still sends only the error's type name, never its text.

Contract (tech-design 8.3 "Events", 11.8 "Screen line number"): `message` is the type name,
`line` the error's line in the page, or null when the browser gives none (0).

How: the real page is served with one script added before `</body>`, under the page's own
nonce, that throws; its line in the document is known. An error with no line (what a browser
reports as 0) is dispatched as an `ErrorEvent`. No service worker, so the changed page is used.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from kitchen_e2e import WORLD, Kitchen

MARKER = "m5-marker-quillpod"


def _errors(db_path: Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT payload FROM events WHERE type = 'client_error' ORDER BY rowid"
        ).fetchall()
    finally:
        conn.close()
    return [json.loads(row[0]) for row in rows]


def _wait_error(page: Any, db_path: Path, type_: str) -> dict[str, Any]:
    for _ in range(60):
        found = [e for e in _errors(db_path) if e["message"] == type_]
        if found:
            assert len(found) == 1, f"M5.3: one event per error: {found!r}"
            return found[0]
        page.clock.run_for(30_000)  # events of a failed send go with the next one
        page.wait_for_timeout(250)
    pytest.fail(f"M5.3: no client_error {type_!r} stored; got {_errors(db_path)!r}")


def test_M5_3_client_error_carries_the_line_and_never_the_text(kitchen: Kitchen) -> None:
    db_path = kitchen.server.db_path
    when = WORLD.ist_instant(kitchen.server.world.empty_day, 10, 0)
    kitchen.context.add_init_script("delete Navigator.prototype.serviceWorker;")
    kitchen.pair_at(when).close()
    lines: list[int] = []

    def broken_page(route: Any) -> None:
        response = route.fetch()
        html = response.text()
        nonce = re.search(r"<script[^>]*\bnonce=[\"']?([^\"'\s>]+)", html)
        assert nonce, "M5.3 setup: the page's script has no nonce"
        head, end, tail = html.rpartition("</body>")
        assert end, "M5.3 setup: the page has no </body>"
        head += f'\n<script nonce="{nonce[1]}">\nthrow new RangeError("{MARKER}");\n</script>\n'
        lines.append(head[: head.index("throw new RangeError")].count("\n") + 1)
        route.fulfill(response=response, body=head + end + tail)

    page = kitchen.context.new_page()
    page.clock.install(time=when)
    page.route(re.compile(r"/kitchen$"), broken_page)
    page.goto(kitchen.server.base + "/kitchen")
    assert len(lines) == 1, "M5.3 setup: the changed page was not used"

    thrown = _wait_error(page, db_path, "RangeError")
    assert thrown.get("line") == lines[0], (
        f"M5.3: client_error must carry the error's line in the page ({lines[0]}): {thrown!r}"
    )

    page.evaluate(
        """(text) => window.dispatchEvent(new ErrorEvent('error', {
            error: new EvalError(text), message: 'Uncaught EvalError: ' + text,
            filename: location.href, lineno: 0, colno: 0,
        }))""",
        MARKER,
    )
    unknown = _wait_error(page, db_path, "EvalError")
    assert unknown.get("line") is None, "M5.3: null when the browser gives no line (0)"
    for sent in (thrown, unknown):
        assert set(sent) <= {"message", "load_ms", "line"}
        assert MARKER not in json.dumps(sent), "M5.3: the error's text never leaves the page"

"""Unit tests for the Report a problem button (M5, tech-design 11.8)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from app import alerts, db
from app.bot import report
from app.bot.poller import BotUser, Incoming


class _Client:
    def __init__(self) -> None:
        self.links: list[tuple[str, str]] = []

    async def send_links(self, chat_id: int, text: str, links: Any) -> None:
        self.links += links


def test_an_odd_alert_kind_does_not_lose_the_report(tmp_path: Path) -> None:
    path = tmp_path / "ladle.db"
    db.migrate(path)
    conn = db.connect(path)
    with conn:
        alerts.raise_alert(conn, "login_needed:Synthetic Label " + "x" * 80, "synthetic")
    client: Any = _Client()
    user = BotUser(user_id=1, chat_id=1, role="k", admin=True, told_cook=False)
    tap = Incoming(1, 1, user, " report a PROBLEM ", False, None)
    assert report.is_tap(tap)

    asyncio.run(report.Reports(path, client).on_tap(tap))

    (payload,) = conn.execute("SELECT payload FROM events WHERE type = 'problem_report'").fetchone()
    conn.close()
    (kind,) = json.loads(payload)["open_alerts"]
    assert kind.startswith("login_needed:synthetic_label_") and len(kind) == 64
    assert [label for label, _url in client.links] == ["Draft issue"]

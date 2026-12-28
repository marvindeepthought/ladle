"""The "Report a problem" button (issue M5, tech-design 11.8).

One tap by an admin, no model call: a `problem_report` event with codes, times and the release,
then a reply with a prefilled GitHub issue that he completes and submits himself. Never what
anyone typed, a dish, a name or a Telegram ID (prd 8.6).
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from pathlib import Path

from app import __version__, alerts, bugs, clock, db, errors, events
from app.bot.poller import Incoming
from app.bot.telegram import TelegramClient

LABEL = "Report a problem"
ACTION = "report_problem"
REPLY = (
    "Logged. To file it, tap Draft issue, add what went wrong and submit. The issue is public, "
    "so leave out names, dishes and bills."
)
LAST_ACTIONS = 5
RELEASE_MAX = 64
CODE_MAX = 64


def is_tap(incoming: Incoming) -> bool:
    return incoming.user.admin and incoming.text.strip().casefold() == LABEL.casefold()


def _code(kind: str) -> str:
    """An alert kind as the event takes it, so that an odd one can't lose the report."""
    return re.sub(r"[^a-z0-9_:.\-]", "_", kind.lower())[:CODE_MAX]


class Reports:
    def __init__(self, db_path: Path, client: TelegramClient) -> None:
        self.db_path = db_path
        self.client = client

    async def on_tap(self, incoming: Incoming) -> None:
        draft = self._store(clock.now())
        await self.client.send_links(incoming.user.chat_id, REPLY, [(draft.label, draft.url)])

    def _store(self, now: datetime) -> bugs.Draft:
        """Write the event and commit it, so a failed send can't lose the report."""
        release = re.sub(r"[^A-Za-z0-9_.\-]", "_", errors.release())[:RELEASE_MAX]
        conn = db.connect(self.db_path)
        try:
            with conn:
                last_actions = [
                    str(action)
                    for (action,) in conn.execute(
                        "SELECT json_extract(payload, '$.action') FROM events"
                        " WHERE type = 'bot_message' ORDER BY server_ts DESC, rowid DESC LIMIT ?",
                        (LAST_ACTIONS,),
                    )
                ]
                (seen_at,) = conn.execute(
                    "SELECT MAX(server_ts) FROM events WHERE type = 'heartbeat'"
                ).fetchone()
                open_alerts = [_code(alert.kind) for alert in alerts.open_alerts(conn)]
                events.record(
                    conn,
                    {
                        "event_id": str(uuid.uuid4()),
                        "type": "problem_report",
                        "device_role": "household",
                        "app_version": __version__,
                        "device_ts": now.isoformat(timespec="milliseconds"),
                        "payload": {
                            "release": release,
                            "last_actions": last_actions,
                            "kitchen_seen_at": seen_at,
                            "open_alerts": open_alerts,
                        },
                    },
                )
        finally:
            conn.close()
        kitchen_seen_at = datetime.fromisoformat(seen_at) if seen_at else None
        return bugs.problem_draft(now, release, last_actions, kitchen_seen_at, open_alerts)

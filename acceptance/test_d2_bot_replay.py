"""D2 Bot replay (GitHub issue #47; specs/prd.md 13, specs/tech-design.md 6.10).

Criterion D2 (prd 13 pass line): "every write needed Confirm, the proposal said exactly what
changed, no double change, mirror line arrived", from the recorded phrasings replayed into
the test bot, including two users changing the same meal at once.

The phrasings, the test bot and the phone are the runbook's (`specs/dry-runs.md`); "the
proposal said exactly what changed" is read by a person on the phone. What a machine checks is
`python -m app.dryrun check D2 --since <fake start>` (tech-design 6.10, "What check checks"):

    - every `meal_swapped`, `meal_status_set` with `via` `bot`, `note_added` and
      `note_cancelled` since --since is matched by a `confirmed` proposal (count of changes
      no more than confirmed proposals: nothing changed without Confirm);
    - at least one proposal `stale` (the second Confirm of the same meal);
    - no slot with two confirmed `swap_meal` proposals for the same `row_version`;
    - one delivered `bot_push` of kind `mirror` per other user for every confirmed proposal.

Fixture (synthetic, written as B3/B5/B8/B9 write them, tech-design 8.4 to 8.9): `proposals`
rows in the section 4 columns with their `bot_proposal` events, the change events, and the
mirror pushes. Two allowed users (k and w, BOT_USERS passed to the CLI), so "per other user"
is one mirror line per confirmed proposal. Each failing case breaks exactly one line.
"""

from __future__ import annotations

import importlib.util
import json
import secrets
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

KIT_FILE = Path(__file__).resolve().parent / "fixtures" / "d" / "kit.py"


def _load_kit() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ladle_dryrun_kit", KIT_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("ladle_dryrun_kit", module)
    spec.loader.exec_module(module)
    return module


K = _load_kit()
TAG = "D2"
SUN = K.base_sunday()
MON = SUN - timedelta(days=6)
TUE, WED = MON + timedelta(days=1), MON + timedelta(days=2)
SINCE = K.ist(MON, 8)
OTHER = {"k": "w", "w": "k"}


@pytest.fixture
def kit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    with K.make_kit(TAG, tmp_path, monkeypatch) as made:
        yield made


class Replay:
    def __init__(self, kit: Any) -> None:
        self.kit = kit

    def proposal(
        self,
        action: str,
        role: str,
        outcome: str | None,
        at: datetime,
        *,
        touched: str | None = None,
        version: int | None = None,
        fields: dict[str, Any] | None = None,
        mirror: bool | None = True,
    ) -> str:
        """One proposal decided at `at`, its bot_proposal event and, when confirmed, the
        mirror line to the other user (`mirror` None: no push; False: undelivered)."""
        pid = secrets.token_hex(11)
        created = at - timedelta(minutes=2)
        with self.kit.conn() as conn:
            conn.execute(
                "INSERT INTO proposals (id, role, chat_ref, action, fields, touched_row,"
                " row_version, message_id, created_at, expires_at, outcome, decided_at,"
                " reproposed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    pid,
                    role,
                    role,
                    action,
                    json.dumps(fields or {}),
                    touched,
                    version,
                    4242,
                    K.ts(created),
                    K.ts(created + timedelta(minutes=30)),
                    outcome,
                    K.ts(at) if outcome else None,
                ),
            )
        if outcome:
            self.kit.record(
                "bot_proposal",
                {"proposal_id": pid, "action": action, "row_version": version, "outcome": outcome},
                at,
            )
        if outcome == "confirmed" and mirror is not None:
            self.kit.push("mirror", at + timedelta(seconds=1), OTHER[role], run_id=None,
                          delivered=mirror)  # fmt: skip
        return pid

    def swapped(self, day: Any, slot: str, at: datetime) -> None:
        self.kit.record(
            "meal_swapped",
            {
                "date": day.isoformat(),
                "slot": slot,
                "from_dish": 1,
                "to_dish": 2,
                "offered_rank": 1,
                "via": "bot",
            },
            at,
        )

    def status(self, day: Any, slot: str, at: datetime) -> None:
        self.kit.record(
            "meal_status_set",
            {
                "date": day.isoformat(),
                "slot": slot,
                "status": "skipped",
                "changed_by": "w",
                "previous_status": "planned",
                "via": "bot",
            },
            at,
        )

    def note(self, etype: str, note_id: int, at: datetime) -> None:
        self.kit.record(etype, {"note_id": note_id, "parsed_type": "item_out"}, at)


def _replay(kit: Any, case: str | None = None) -> None:
    r = Replay(kit)
    # Before --since: a change with no proposal at all (an earlier sitting); never counted.
    r.swapped(TUE, "dinner", SINCE - timedelta(hours=3))

    # Both users ask to swap Tuesday lunch at once: k confirms first, w's Confirm is stale.
    t = K.ist(MON, 10)
    r.proposal("swap_meal", "k", "confirmed", t, touched=f"meal:{TUE}:lunch", version=2,
               fields={"date": TUE.isoformat(), "slot": "lunch", "main": 2})  # fmt: skip
    r.swapped(TUE, "lunch", t)
    if case == "double_change":
        r.proposal("swap_meal", "w", "confirmed", t + timedelta(seconds=20),
                   touched=f"meal:{TUE}:lunch", version=2,
                   fields={"date": TUE.isoformat(), "slot": "lunch", "main": 3})  # fmt: skip
        r.swapped(TUE, "lunch", t + timedelta(seconds=20))
    elif case != "no_stale":
        r.proposal("swap_meal", "w", "stale", t + timedelta(seconds=20),
                   touched=f"meal:{TUE}:lunch", version=2,
                   fields={"date": TUE.isoformat(), "slot": "lunch", "main": 3})  # fmt: skip

    # w skips Wednesday dinner.
    t = K.ist(MON, 11)
    mirror: bool | None = True
    if case == "missing_mirror":
        mirror = None
    elif case == "undelivered_mirror":
        mirror = False
    r.proposal("skip_meal", "w", "confirmed", t, touched=f"meal:{WED}:dinner", version=1,
               fields={"date": WED.isoformat(), "slot": "dinner"}, mirror=mirror)  # fmt: skip
    r.status(WED, "dinner", t)

    # k adds a note, then cancels it (kind none: no touched row, no version).
    t = K.ist(MON, 12)
    r.proposal("add_note", "k", "confirmed", t, fields={"type": "item_out"})
    r.note("note_added", 1, t)
    r.proposal("cancel_note", "k", "confirmed", t + timedelta(minutes=5), fields={"note_id": 1})
    r.note("note_cancelled", 1, t + timedelta(minutes=5))

    # A proposal cancelled and one expired: no change, no mirror.
    r.proposal("skip_day", "k", "cancelled", K.ist(MON, 13), touched=f"day:{WED}", version=1)
    r.proposal("skip_day", "w", "expired", K.ist(MON, 14), touched=f"day:{WED}", version=1)

    if case == "unconfirmed_change":
        r.swapped(WED, "lunch", K.ist(MON, 15))
    if case == "unconfirmed_status":
        r.status(TUE, "dinner", K.ist(MON, 15))
    if case == "unconfirmed_note":
        r.note("note_added", 2, K.ist(MON, 15))


def test_D2_check_passes_a_clean_replay(kit: Any) -> None:
    _replay(kit)
    kit.set_clock(K.ist(MON, 21))
    kit.assert_check_passes("D2", SINCE)


@pytest.mark.parametrize(
    ("case", "why"),
    [
        ("unconfirmed_change", "a meal_swapped has no confirmed proposal"),
        ("unconfirmed_status", "a bot meal_status_set has no confirmed proposal"),
        ("unconfirmed_note", "a note_added has no confirmed proposal"),
        ("no_stale", "no proposal was stale (the second Confirm of the same meal is missing)"),
        ("double_change", "one slot has two confirmed swap_meal proposals for one row_version"),
        ("missing_mirror", "a confirmed proposal has no mirror line to the other user"),
        ("undelivered_mirror", "a confirmed proposal's mirror line was not delivered"),
    ],
    ids=lambda v: v if "_" in v and " " not in v else None,
)
def test_D2_check_fails_when_a_line_breaks(kit: Any, case: str, why: str) -> None:
    _replay(kit, case)
    kit.set_clock(K.ist(MON, 21))
    kit.assert_check_fails("D2", SINCE, why)


def test_D2_check_reads_only_since(kit: Any) -> None:
    """The same replay judged from a --since after all of it: nothing since then, so there is
    no stale proposal and the run fails on that line. (The clean replay already holds a change
    without a proposal before its --since, which must not be counted.)"""
    _replay(kit)
    kit.set_clock(K.ist(MON, 21))
    kit.assert_check_fails("D2", K.ist(MON, 16), "nothing (no stale proposal) is since --since")

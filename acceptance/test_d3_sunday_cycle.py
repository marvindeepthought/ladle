"""D3 Sunday cycle (GitHub issue #48; specs/prd.md 13, specs/tech-design.md 6.10).

Criterion D3 (prd 13 pass line): "bill lines match the paper bill, plan obeys the rules
(sambar gap), plan on screen", from an old veg-bill photo -> bill reply -> 9 PM week plan ->
kitchen shows Monday lunch, on a fake clock.

Comparing lines with the paper bill and looking at the screen are the runbook's
(`specs/dry-runs.md`). What these tests check is the kit's part (tech-design 6.10):

    D3.seed   `seed <file>...` imports the F4 seed files into the live database; a file with
              any problem: exit 1, nothing written, only the problem count printed.
    D3.job    `job <name>` runs one registered job through `jobs.run` at the fake time, in
              the CLI's own process: the week plan's `runs` row and `plan_generated` event
              carry the fake time; an unknown job is a usage error (exit 2).
    D3.check  `check D3 --since`: one purchase from a bot photo since --since, `applied`,
              with `intake_extracted.total_ok` true and its line count; a `week_plan` run
              started at or after the fake Sunday 21:00 IST, ended `ok` or `fallback:...`,
              plan stored; `rules.check` on the stored week finds no violation outside the
              slots whose `plan_generated` lists a relaxation; Monday lunch has dishes.

Fixture: the synthetic P3 catalog and usual haul (acceptance/fixtures/p3) seeded through the
CLI, items rows by SQL (F6's items file is not built yet), and a bill made the way I3 makes
one from a photo (tech-design 6.7: `intake.new_purchase(source="photo")` with
`bill_uploaded`, `save_extraction`, `check_and_apply`) at the fake Sunday 18:00, since the
photo itself would need the model. The week plan is the real P3 job, run by the CLI with no
model key (code planning, 6.8), so its plan obeys the rules as P3 stores it.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import re
import sqlite3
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
TAG = "D3"
SUN = K.base_sunday()
NEXT_MON = SUN + timedelta(days=1)
SINCE = K.ist(SUN, 17)
BILL_AT = K.ist(SUN, 18)
STORE = f"Synthetic Veg Stall {K.PRIVATE_MARKER}"
# (raw name, item, qty, unit, price): invented lines.
LINES = (
    ("Zorbeet loose", "zorbeet", 1.0, "kg", 60.0),
    ("Plumroot", "plumroot", 0.5, "kg", 45.0),
    ("Frostleaf bunch", "frostleaf", 2.0, "bunch", 30.0),
)


@pytest.fixture
def kit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    with K.make_kit(TAG, tmp_path, monkeypatch) as made:
        yield made


def _bill(kit: Any, *, total_off: float = 0.0) -> int:
    """A veg-shop bill as I3 stores a photo's: purchase, bill_uploaded, extraction, check."""
    clock = K.import_module("app.clock", "the fake clock", TAG)
    intake = K.import_module("app.intake", "bill intake, tech-design 6.2", TAG)
    events = K.import_module("app.events", "the event store", TAG)
    lines = [
        intake.Line(raw_name=r, qty=q, unit=u, price=p, item=i, category="vegetable")
        for r, i, q, u, p in LINES
    ]
    total = sum(p for *_, p in LINES) + total_off
    extraction = intake.Extraction(
        store=STORE, purchased_on=SUN.isoformat(), order_ref=None, total=total, lines=lines
    )
    with clock.frozen(BILL_AT), contextlib.closing(sqlite3.connect(kit.db_path)) as conn:
        with conn:
            pid = int(intake.new_purchase(conn, source="photo", raw_path=None))
            raw = {
                "event_id": "8f0c4f0e-6c55-4d38-9d8e-0d3a3b1a7c01",
                "type": "bill_uploaded",
                "device_role": "household",
                "app_version": "0.0.0-test",
                "device_ts": BILL_AT.isoformat(),
                "payload": {"purchase_id": pid, "size_kb": 180},
            }
            assert events.record(conn, raw) is True
            intake.save_extraction(conn, pid, extraction)
        with conn:
            outcome = intake.check_and_apply(conn, pid)
    expected = "applied" if total_off == 0 else "invalid"
    assert outcome.state == expected, f"D3 fixture: the bill is {outcome.state}, not {expected}"
    return pid


def _week_plan(kit: Any, at: datetime) -> Any:
    kit.set_clock(at)
    res = kit.cli("job", "week_plan")
    assert res.code == 0, (
        f"D3: `job week_plan` at the fake Sunday must run P3's job and exit 0 (6.10), got "
        f"{res.code}:\n{res.text[-2500:]}"
    )
    kit.assert_private(res, extra=(STORE,))
    return res


# --- D3.seed ----------------------------------------------------------------------------


def test_D3_seed_imports_the_seed_files(kit: Any) -> None:
    res = kit.cli("seed", str(K.P3_CATALOG), str(K.P3_HAUL))
    assert res.code == 0, f"D3: `seed` must import F4's seed files, got {res.code}:\n{res.text}"
    catalog = json.loads(K.P3_CATALOG.read_text(encoding="utf-8"))["dishes"]
    haul = json.loads(K.P3_HAUL.read_text(encoding="utf-8"))["usual_haul"]
    assert kit.count("SELECT COUNT(*) FROM dishes") == len(catalog), "D3: dishes not imported"
    assert kit.count("SELECT COUNT(*) FROM usual_haul") == len(haul), "D3: haul not imported"
    kit.assert_private(res)


def test_D3_seed_with_a_bad_file_writes_nothing_and_prints_only_a_count(kit: Any) -> None:
    res = kit.cli("seed", str(K.P3_CATALOG), str(K.BAD_CATALOG))
    assert res.code == 1, f"D3: `seed` with a bad file must exit 1 (6.10), got {res.code}"
    assert kit.count("SELECT COUNT(*) FROM dishes") == 0, "D3: a refused seed wrote dishes"
    assert kit.count("SELECT COUNT(*) FROM usual_haul") == 0, "D3: a refused seed wrote haul"
    assert re.search(r"\b[1-9][0-9]*\b", res.out), (
        f"D3: a refused seed prints the problem count (6.10), got:\n{res.text[-1500:]}"
    )
    names = [d.get("name_en", "") for d in json.loads(K.BAD_CATALOG.read_text())["dishes"]]
    names += [d["name_en"] for d in json.loads(K.P3_CATALOG.read_text())["dishes"]]
    kit.assert_private(res, extra=tuple(n for n in names if isinstance(n, str) and n))


# --- D3.job -----------------------------------------------------------------------------


def test_D3_job_runs_the_week_plan_at_the_fake_time(kit: Any) -> None:
    kit.seed_catalog()
    _week_plan(kit, K.ist(SUN, 21))
    with kit.conn() as conn:
        runs = [dict(r) for r in conn.execute("SELECT * FROM runs WHERE kind = 'week_plan'")]
        plans = [
            dict(r)
            for r in conn.execute("SELECT server_ts FROM events WHERE type = 'plan_generated'")
        ]
        lunch = conn.execute(
            "SELECT COUNT(*) FROM meals WHERE date = ? AND slot = 'lunch' AND status = 'planned'",
            (NEXT_MON.isoformat(),),
        ).fetchone()[0]
    assert len(runs) == 1, f"D3: one week_plan run expected, got {len(runs)}"
    started = K.parse_ts(runs[0]["started_at"])
    assert K.ist(SUN, 21) <= started <= K.ist(SUN, 21, 10), (
        f"D3: the job runs at the fake time (Sunday 21:00 IST), its run started {started}"
    )
    assert plans and all(
        K.ist(SUN, 21) <= K.parse_ts(p["server_ts"]) <= K.ist(SUN, 21, 10) for p in plans
    ), "D3: plan_generated's server_ts is the fake time"
    assert lunch >= 1, "D3: the week plan planned the coming Monday's lunch"


def test_D3_job_unknown_name_is_a_usage_error(kit: Any) -> None:
    res = kit.cli("job", "no_such_job")
    assert res.code == 2, f"D3: `job no_such_job` is a usage error: exit 2, got {res.code}"
    assert kit.count("SELECT COUNT(*) FROM runs") == 0


# --- D3.check ---------------------------------------------------------------------------


def test_D3_check_passes_a_sunday_cycle(kit: Any) -> None:
    kit.seed_catalog()
    _bill(kit)
    _week_plan(kit, K.ist(SUN, 21))
    kit.assert_check_passes("D3", SINCE)


@pytest.mark.parametrize(
    ("case", "why"),
    [
        ("no_bill", "no purchase came from a bot photo since --since"),
        ("invalid_bill", "the bot-photo bill failed its check (not applied, total_ok false)"),
        ("no_job", "no week_plan run was made"),
        ("early_job", "the week_plan run started before the fake Sunday 21:00 IST"),
        ("broken_rule", "a stored meal breaks a hard rule outside any relaxed slot"),
        ("no_monday_lunch", "Monday lunch has no dishes"),
    ],
    ids=lambda v: v if "_" in v and " " not in v else None,
)
def test_D3_check_fails_when_a_line_breaks(kit: Any, case: str, why: str) -> None:
    kit.seed_catalog()
    if case == "invalid_bill":
        _bill(kit, total_off=50.0)
    elif case != "no_bill":
        _bill(kit)
    if case == "early_job":
        _week_plan(kit, K.ist(SUN, 20))
    elif case != "no_job":
        _week_plan(kit, K.ist(SUN, 21))
    if case == "broken_rule":
        _break_a_rule(kit)
    if case == "no_monday_lunch":
        with kit.conn() as conn:
            conn.execute(
                "UPDATE meals SET status = 'skipped', row_version = row_version + 1"
                " WHERE date = ? AND slot = 'lunch'",
                (NEXT_MON.isoformat(),),
            )
    kit.assert_check_fails("D3", SINCE, why)


def _break_a_rule(kit: Any) -> None:
    """Put Monday lunch's main dish into Tuesday lunch as well (rule 3: every catalog dish
    here has a repeat gap of 3 cook days), in a slot the plan did not relax."""
    with kit.conn() as conn:
        mon = conn.execute(
            "SELECT dish_id FROM meals WHERE date = ? AND slot = 'lunch' AND position = 0",
            (NEXT_MON.isoformat(),),
        ).fetchone()
        assert mon is not None, "D3 fixture: Monday lunch was not planned"
        tue = (NEXT_MON + timedelta(days=1)).isoformat()
        changed = conn.execute(
            "UPDATE meals SET dish_id = ?, row_version = row_version + 1"
            " WHERE date = ? AND slot = 'lunch' AND position = 0 AND status = 'planned'",
            (mon[0], tue),
        ).rowcount
        assert changed == 1, "D3 fixture: Tuesday lunch was not planned"
        relaxed = conn.execute(
            "SELECT payload FROM events WHERE type = 'plan_generated'"
        ).fetchall()
    for (payload,) in relaxed:
        for slot in json.loads(payload)["slots"]:
            if (slot["date"], slot["slot"]) in ((tue, "lunch"), (NEXT_MON.isoformat(), "lunch")):
                assert not slot["relaxations"], "D3 fixture: pick a slot with no relaxation"

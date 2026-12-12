"""D1 Kitchen day (GitHub issue #46; specs/prd.md 13, specs/tech-design.md 6.10).

Criterion D1 (prd 13 pass line): "right slot at 14:59 and 15:00, offline dot and audio from
cache, Sunday message, no blank screen", run on the real kitchen device with the fake clock
stepped through a cook day and a Sunday and the network pulled once.

A dry run is a person's sitting; what these tests check is the kit it runs on (tech-design
6.10), the part of the pass line a machine can check, and the shared switch and clock every
D run rests on (D1 is the first run that steps the clock, so the shared parts live here):

    D1.switch   LADLE_DRY_RUN=1 turns the kit on; any other value or none is off, and every
                CLI command except `status` and `check` then exits 2 and writes nothing.
    D1.status   `status` names which secrets are set, never their values.
    D1.clock    `clock set|step|show`: the fake time printed in IST, forward only, usage
                errors exit 2.
    D1.offset   the state file `dryrun.json` next to the database reaches the running app's
                `clock.now()` (real time plus offset, re-read when the file changes, no
                restart), `clock.frozen` still wins, `clock.dry_run_offset()`; a missing or
                bad file, or a negative or non-finite offset, is offset 0; switch off is 0.
    D1.kitchen  `GET /kitchen` carries the offset in ms in `<meta name="ladle-clock-offset">`
                (0 with the switch off) and has the `#dry-run` label element.
    D1.clips    `clips` makes K4 silent clips so every active dish has a chosen playable
                clip (audio from the cache needs one); a second run makes none.
    D1.check    `check D1 --since`: meal_shown for lunch and dinner on one cook date, one
                from_cache true, one heartbeat offline, one audio_play, no client_error, all
                since --since; any one missing (or a client_error) fails.

The browser half (the page picks the slot from the device clock plus the offset and shows
DRY RUN) is `acceptance/e2e/test_d1_e2e_dry_run_kitchen.py`. What only a person can see
(the screen on the real device) stays in the runbook, `specs/dry-runs.md`.

Everything runs on temp files; the CLI is a local subprocess with no key, no token and every
proxy pointed at a local counter. Fixtures are synthetic.
"""

from __future__ import annotations

import importlib.util
import json
import math
import re
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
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
TAG = "D1"
SUN = K.base_sunday()
MON = SUN - timedelta(days=6)
TUE = MON + timedelta(days=1)


@pytest.fixture
def kit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    with K.make_kit(TAG, tmp_path, monkeypatch) as made:
        yield made


def _app_clock(kit: Any, monkeypatch: pytest.MonkeyPatch, switch: str | None = "1") -> Any:
    """app.clock imported fresh with the kit's database and the switch as given."""
    monkeypatch.setenv(K.DB_ENV, str(kit.db_path))
    if switch is None:
        monkeypatch.delenv(K.SWITCH, raising=False)
    else:
        monkeypatch.setenv(K.SWITCH, switch)
    K.purge_app_modules(monkeypatch)
    clock = K.import_module("app.clock", "the fake clock, tech-design 6.1 and 6.10", TAG)
    if not callable(getattr(clock, "dry_run_offset", None)):
        pytest.fail("D1: app.clock has no dry_run_offset() (tech-design 6.10, shifted clock)")
    return clock


def _real() -> datetime:
    return datetime.now(UTC)


def _close(a: datetime, b: datetime, within_s: float, what: str) -> None:
    gap = abs((a - b).total_seconds())
    assert gap <= within_s, f"D1: {what}: {a.isoformat()} vs {b.isoformat()} ({gap:.0f} s apart)"


# --- D1.switch --------------------------------------------------------------------------

WRITE_COMMANDS = [
    ("clock", "set", "__T__"),
    ("clock", "step", "1h"),
    ("clock", "show"),
    ("seed", str(K.P3_CATALOG)),
    ("job", "week_plan"),
    ("clips",),
    ("preload-spend", "1.0"),
    ("fingerprint",),
    ("restore-check",),
]


def _command_id(command: tuple[str, ...]) -> str:
    return "-".join(command[:2]) if command[0] == "clock" else command[0]


@pytest.mark.parametrize("command", WRITE_COMMANDS, ids=_command_id)
def test_D1_switch_off_every_command_but_status_and_check_exits_2(
    kit: Any, command: tuple[str, ...]
) -> None:
    args = [K.arg(K.ist(MON, 10)) if a == "__T__" else a for a in command]
    before = {t: kit.count(f"SELECT COUNT(*) FROM {t}") for t in ("dishes", "runs", "llm_calls")}  # noqa: S608
    res = kit.cli(*args, switch=False)
    assert res.code == 2, (
        f"D1: with LADLE_DRY_RUN unset, `{' '.join(args)}` must exit 2 and write nothing "
        f"(tech-design 6.10, CLI), got {res.code}:\n{res.text[-1500:]}"
    )
    assert not kit.state_file.exists(), "D1: the switch is off, yet dryrun.json was written"
    after = {t: kit.count(f"SELECT COUNT(*) FROM {t}") for t in before}  # noqa: S608
    assert after == before, f"D1: switch off, yet `{args[0]}` wrote rows: {before} -> {after}"
    assert not kit.media.exists() or not any(kit.media.rglob("*")), (
        f"D1: switch off, yet `{args[0]}` wrote media files"
    )


@pytest.mark.parametrize("value", ["0", "true", "yes", "on", "", "1 "])
def test_D1_switch_only_the_value_1_turns_it_on(kit: Any, value: str) -> None:
    res = kit.cli("clock", "set", K.arg(K.ist(MON, 10)), extra={K.SWITCH: value})
    assert res.code == 2 and not kit.state_file.exists(), (
        f"D1: LADLE_DRY_RUN={value!r} is not `1`, so the kit is off (tech-design 6.10 "
        f"'any other value is off'); `clock set` must exit 2, got {res.code}"
    )


def test_D1_switch_on_clock_set_writes_the_state_file(kit: Any) -> None:
    kit.set_clock(K.ist(MON, 10))
    assert kit.state_file.is_file(), (
        "D1: `clock set` must write <directory of LADLE_DB_PATH>/dryrun.json (tech-design 6.10)"
    )
    data = json.loads(kit.state_file.read_text(encoding="utf-8"))
    assert isinstance(data, dict) and set(data) == {"offset_s"}, (
        f'D1: dryrun.json must be {{"offset_s": <number>}}, got keys {sorted(data)!r}'
    )
    expected = (K.ist(MON, 10) - _real()).total_seconds()
    assert isinstance(data["offset_s"], int | float) and abs(data["offset_s"] - expected) < 300, (
        "D1: offset_s must be the fake time minus the real time, in seconds"
    )


# --- D1.status --------------------------------------------------------------------------

SECRET_NAMES = ("ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "BOT_USERS", "KITCHEN_SECRET")


@pytest.mark.parametrize("switch", [True, False], ids=["on", "off"])
def test_D1_status_names_secrets_never_values(kit: Any, switch: bool) -> None:
    extra = {
        "ANTHROPIC_API_KEY": K.FAKE_KEY,
        "TELEGRAM_BOT_TOKEN": K.FAKE_TOKEN,
        "KITCHEN_SECRET": K.FAKE_SECRET,
    }
    res = kit.cli("status", switch=switch, extra=extra)
    assert res.code == 0, (
        f"D1: `status` works with the switch {'on' if switch else 'off'} (tech-design 6.10), "
        f"got {res.code}:\n{res.text[-1500:]}"
    )
    for name in SECRET_NAMES:
        assert name in res.out, f"D1: `status` must say whether {name} is set (names only)"
    kit.assert_private(res, extra=(K.USERS_RAW,))
    assert re.search(r"\b(on|off)\b", res.out, re.IGNORECASE), (
        "D1: `status` must say whether the switch is on or off"
    )


# --- D1.clock ---------------------------------------------------------------------------


def _shows(res: Any, when: datetime) -> bool:
    w = when.astimezone(K.IST)
    return w.date().isoformat() in res.out and w.strftime("%H:%M") in res.out


def test_D1_clock_set_step_show_print_the_fake_time_in_ist(kit: Any) -> None:
    start = K.ist(MON, 9)
    res = kit.set_clock(start)
    assert _shows(res, start), f"D1: `clock set` must print the new fake time in IST:\n{res.out}"
    for step, total in (("90m", timedelta(minutes=90)), ("5h", timedelta(hours=6, minutes=30))):
        res = kit.cli("clock", "step", step)
        assert res.code == 0, f"D1: `clock step {step}` must exit 0, got {res.code}:\n{res.text}"
        assert _shows(res, start + total), (
            f"D1: after `clock step {step}` the fake time printed in IST must be "
            f"{(start + total).strftime('%Y-%m-%d %H:%M')}:\n{res.out}"
        )
    res = kit.cli("clock", "step", "1d")
    assert res.code == 0 and _shows(res, start + timedelta(days=1, hours=6, minutes=30)), (
        f"D1: `clock step 1d` moves the fake time one day:\n{res.text}"
    )
    res = kit.cli("clock", "show")
    assert res.code == 0 and _shows(res, start + timedelta(days=1, hours=6, minutes=30)), (
        f"D1: `clock show` prints the fake time in IST:\n{res.text}"
    )


def test_D1_clock_only_moves_forward(kit: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    kit.set_clock(K.ist(TUE, 15))
    before = kit.state_file.read_bytes()
    res = kit.cli("clock", "set", K.arg(K.ist(TUE, 14, 59)))
    assert res.code != 0, (
        "D1: `clock set` to a time earlier than the current fake time must be refused "
        "(tech-design 6.10: the offset only moves forward)"
    )
    assert kit.state_file.read_bytes() == before, "D1: a refused `clock set` changed the offset"
    clock = _app_clock(kit, monkeypatch)
    _close(clock.now(), K.ist(TUE, 15), 180, "after a refused backward set, the fake time")


@pytest.mark.parametrize(
    "args",
    [
        ("clock", "set", "2031-01-06T10:00:00"),  # no offset
        ("clock", "set", "not-a-time"),
        ("clock", "step", "5x"),
        ("clock", "step", "-1h"),
        ("clock", "step"),
        ("clock",),
        ("no-such-command",),
        ("check", "D9", "--since", "2031-01-06T10:00:00+05:30"),
        ("check", "D1"),
    ],
    ids=lambda a: " ".join(a),
)
def test_D1_clock_and_cli_usage_errors_exit_2(kit: Any, args: tuple[str, ...]) -> None:
    res = kit.cli(*args)
    assert res.code == 2, f"D1: `{' '.join(args)}` is a usage error: exit 2, got {res.code}"
    assert not kit.state_file.exists(), "D1: a usage error wrote dryrun.json"


# --- D1.offset --------------------------------------------------------------------------


def test_D1_offset_reaches_clock_now_and_follows_each_step(
    kit: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = K.ist(MON, 10)
    kit.set_clock(fake)
    clock = _app_clock(kit, monkeypatch)
    now = clock.now()
    assert now.tzinfo is not None and now.utcoffset() == timedelta(0), (
        "D1: clock.now() stays a timezone-aware UTC datetime with the switch on"
    )
    _close(now, fake, 180, "with the switch on, clock.now() is real time plus the offset")
    assert clock.now_ist().date() == MON, "D1: clock.now_ist() follows the offset"
    offset = clock.dry_run_offset()
    assert isinstance(offset, timedelta), "D1: dry_run_offset() returns a timedelta"
    _close(_real() + offset, fake, 180, "dry_run_offset() is the offset in effect")
    # The fake clock ticks with real time.
    later = clock.now()
    assert later >= now, "D1: the shifted clock never goes back"
    # clock.frozen still wins inside its block.
    pinned = K.ist(SUN + timedelta(days=30), 7)
    with clock.frozen(pinned):
        assert clock.now() == pinned, "D1: clock.frozen still wins with the switch on"
    # A step in the CLI reaches this process at its next clock.now(), without a reimport.
    res = kit.cli("clock", "step", "5h")
    assert res.code == 0, f"D1: `clock step 5h` failed:\n{res.text}"
    _close(clock.now(), fake + timedelta(hours=5), 180, "after `clock step 5h`, clock.now()")
    _close(
        _real() + clock.dry_run_offset(),
        fake + timedelta(hours=5),
        180,
        "dry_run_offset() after a step",
    )


@pytest.mark.parametrize("switch", [None, "0", "true"], ids=["unset", "0", "true"])
def test_D1_offset_is_zero_with_the_switch_off(
    kit: Any, monkeypatch: pytest.MonkeyPatch, switch: str | None
) -> None:
    kit.set_clock(K.ist(MON, 10))
    clock = _app_clock(kit, monkeypatch, switch=switch)
    assert clock.dry_run_offset() == timedelta(0), "D1: switch off -> dry_run_offset() is zero"
    _close(clock.now(), _real(), 5, "switch off -> clock.now() is the real time")


@pytest.mark.parametrize(
    "content",
    [
        None,  # missing
        "not json",
        "",
        "[]",
        "{}",
        '{"offset_s": "86400"}',
        '{"offset_s": -86400}',
        '{"offset_s": NaN}',
        '{"offset_s": Infinity}',
        '{"offset_s": 1e400}',
        '{"offset_s": null}',
    ],
    ids=lambda c: "missing" if c is None else (c or "empty"),
)
def test_D1_bad_state_file_means_offset_zero(
    kit: Any, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    if content is not None:
        kit.state_file.write_text(content, encoding="utf-8")
    clock = _app_clock(kit, monkeypatch)
    assert clock.dry_run_offset() == timedelta(0), (
        f"D1: a missing, unreadable or malformed dryrun.json, or a non-finite or negative "
        f"offset, means offset 0 (tech-design 6.10); content {content!r}"
    )
    _close(clock.now(), _real(), 5, "with a bad state file, clock.now() is the real time")


def test_D1_state_file_format_and_reread_on_change(
    kit: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = 40
    kit.state_file.write_text(json.dumps({"offset_s": days * 86400}), encoding="utf-8")
    clock = _app_clock(kit, monkeypatch)
    _close(clock.now(), _real() + timedelta(days=days), 5, "offset_s read from dryrun.json")
    # A changed file (different size and modification time) is read again, no reimport.
    kit.state_file.write_text(json.dumps({"offset_s": days * 86400 + 7200.5}), encoding="utf-8")
    _close(
        clock.now(),
        _real() + timedelta(days=days, hours=2),
        5,
        "dryrun.json is read again when it changes",
    )
    assert math.isclose(clock.dry_run_offset().total_seconds(), days * 86400 + 7200.5, abs_tol=1)


# --- D1.kitchen -------------------------------------------------------------------------

META = re.compile(
    r"<meta\s+[^>]*name=[\"']ladle-clock-offset[\"'][^>]*>", re.IGNORECASE | re.DOTALL
)
CONTENT = re.compile(r"content=[\"'](-?\d+)[\"']", re.IGNORECASE)


def _kitchen_html(kit: Any, monkeypatch: pytest.MonkeyPatch, switch: str | None) -> str:
    monkeypatch.setenv(K.DB_ENV, str(kit.db_path))
    monkeypatch.setenv("KITCHEN_SECRET", K.FAKE_SECRET)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("BOT_USERS", raising=False)
    if switch is None:
        monkeypatch.delenv(K.SWITCH, raising=False)
    else:
        monkeypatch.setenv(K.SWITCH, switch)
    K.purge_app_modules(monkeypatch)
    main = K.import_module("app.main", "the app", TAG)
    from fastapi.testclient import TestClient

    with TestClient(main.app, base_url="https://testserver", follow_redirects=False) as client:
        paired = client.get(f"/k/{K.FAKE_SECRET}")
        assert paired.status_code == 303, f"D1 setup: pairing gave {paired.status_code}"
        page = client.get("/kitchen")
        assert page.status_code == 200, f"D1: GET /kitchen gave {page.status_code}"
        return page.text


def _meta_ms(html: str) -> int:
    tag = META.search(html)
    assert tag, '<meta name="ladle-clock-offset"> is missing from GET /kitchen (6.10)'
    value = CONTENT.search(tag.group(0))
    assert value, "D1: the ladle-clock-offset meta has no whole-number content (milliseconds)"
    return int(value.group(1))


def test_D1_kitchen_page_carries_the_offset_and_the_label(
    kit: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    kit.set_clock(K.ist(MON, 14, 59))
    expected_ms = (K.ist(MON, 14, 59) - _real()).total_seconds() * 1000
    html = _kitchen_html(kit, monkeypatch, "1")
    got = _meta_ms(html)
    assert abs(got - expected_ms) < 300_000, (
        f"D1: the meta must hold the offset in milliseconds (about {expected_ms:.0f}), got {got}"
    )
    import app.clock as clock  # the module the app just loaded

    assert abs(got - clock.dry_run_offset().total_seconds() * 1000) <= 1000, (
        "D1: the meta's offset is the offset in effect (dry_run_offset)"
    )
    assert re.search(r"id=[\"']dry-run[\"']", html), (
        "D1: the kitchen page must have the #dry-run label element (tech-design 6.10)"
    )


def test_D1_kitchen_page_offset_is_zero_with_the_switch_off(
    kit: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    kit.set_clock(K.ist(MON, 10))
    html = _kitchen_html(kit, monkeypatch, None)
    assert _meta_ms(html) == 0, "D1: with the switch off the meta content is 0 (6.10)"


# --- D1.clips ---------------------------------------------------------------------------


def test_D1_clips_gives_every_active_dish_a_playable_chosen_clip(kit: Any) -> None:
    kit.seed_catalog()
    active = kit.count("SELECT COUNT(*) FROM dishes WHERE active = 1")
    assert active > 0
    res = kit.cli("clips")
    assert res.code == 0, f"D1: `clips` must exit 0 (tech-design 6.10):\n{res.text[-2000:]}"
    kit.assert_private(res)
    with kit.conn() as conn:
        dishes = [r[0] for r in conn.execute("SELECT id FROM dishes WHERE active = 1")]
        clips = [dict(r) for r in conn.execute("SELECT * FROM audio_clips WHERE chosen = 1")]
    audio = (kit.media / "audio").resolve()
    for dish in dishes:
        chosen = [c for c in clips if c["dish_id"] == dish]
        assert len(chosen) == 1, f"D1: dish {dish} must have one chosen clip after `clips`"
        path = (audio / chosen[0]["path"]).resolve()
        assert path.is_file() and path.is_relative_to(audio), (
            f"D1: dish {dish}'s chosen clip must be a file under <media>/audio (8.3)"
        )
        assert chosen[0]["provider"] == "silent", "D1: `clips` uses K4's silent provider"
    total = kit.count("SELECT COUNT(*) FROM audio_clips")
    again = kit.cli("clips")
    assert again.code == 0 and kit.count("SELECT COUNT(*) FROM audio_clips") == total, (
        "D1: a second `clips` makes no new clip (dishes already have a playable chosen one)"
    )


# --- D1.check ---------------------------------------------------------------------------

SINCE = K.ist(MON, 8)


def _kitchen_day(kit: Any, *, drop: str | None = None, add: str | None = None) -> None:
    """A good kitchen day on MON, minus `drop` or plus `add`."""

    def shown(slot: str, at: datetime, from_cache: bool, day: Any = MON) -> None:
        kit.record(
            "meal_shown",
            {
                "date": day.isoformat(),
                "slot": slot,
                "dish_ids": [3, 7],
                "plan_version": 1,
                "from_cache": from_cache,
            },
            at,
            role="kitchen",
        )

    if drop != "lunch":
        shown("lunch", K.ist(MON, 10), False)
    if drop != "dinner":
        shown("dinner", K.ist(MON, 15), False)
    if drop not in ("from_cache", "dinner"):
        shown("dinner", K.ist(MON, 15, 5), True)
    if drop != "offline":
        kit.record(
            "heartbeat", {"cache_age_s": 300, "online": False}, K.ist(MON, 15, 4), role="kitchen"
        )
    kit.record("heartbeat", {"cache_age_s": 30, "online": True}, K.ist(MON, 15, 1), role="kitchen")
    if drop != "audio":
        kit.record(
            "audio_play", {"dish_id": 3, "slot": "dinner"}, K.ist(MON, 15, 6), role="kitchen"
        )
    if add == "client_error":
        kit.record(
            "client_error",
            {"message": "TypeError", "load_ms": 900},
            K.ist(MON, 15, 7),
            role="kitchen",
        )
    if add == "dinner_before_since":
        shown("dinner", SINCE - timedelta(hours=20), True, day=MON - timedelta(days=2))
    if add == "dinner_other_day":
        shown("dinner", K.ist(MON, 15, 8), True, day=TUE)


def test_D1_check_passes_a_full_kitchen_day(kit: Any) -> None:
    _kitchen_day(kit)
    kit.set_clock(K.ist(MON, 21))
    kit.assert_check_passes("D1", SINCE)


@pytest.mark.parametrize(
    ("drop", "add", "why"),
    [
        ("lunch", None, "no lunch was shown on the cook date"),
        ("dinner", "dinner_other_day", "lunch and dinner were shown on different dates"),
        ("from_cache", None, "no meal_shown came from the cache"),
        ("offline", None, "no heartbeat was offline"),
        ("audio", None, "no audio_play was stored"),
        (None, "client_error", "a client_error was stored"),
    ],
    ids=["no-lunch", "dinner-other-date", "no-cache", "no-offline", "no-audio", "client-error"],
)
def test_D1_check_fails_when_a_line_is_missing(
    kit: Any, drop: str | None, add: str | None, why: str
) -> None:
    _kitchen_day(kit, drop=drop, add=add)
    kit.set_clock(K.ist(MON, 21))
    kit.assert_check_fails("D1", SINCE, why)


def test_D1_check_reads_only_events_since(kit: Any) -> None:
    # The full day, all before --since: nothing counts.
    _kitchen_day(kit)
    kit.set_clock(K.ist(TUE, 21))
    kit.assert_check_fails("D1", K.ist(TUE, 8), "every kitchen event is before --since")

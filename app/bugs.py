"""The bug stream (issue M4, tech-design 11.7): one list of server and screen errors, compared by
deploy, and a prefilled GitHub issue for each new one.

Reads only. Everything here may end up in a public issue, so it holds codes, places, counts,
times and releases, never an error's text.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from bisect import bisect_right
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlencode

from app import errors, github

DAY = timedelta(days=1)
WORSE_BY = 3
WORSE_TIMES = 2
SCREEN = "kitchen screen"
URL_MAX = 1500
_TYPE_NAME = re.compile(r"[A-Za-z]{1,40}")

Kind = Literal["server", "screen"]


@dataclass(frozen=True)
class Bug:
    key: str
    kind: Kind
    type: str
    place: str
    area: str
    line: int
    first_seen: datetime
    last_seen: datetime
    count: int
    first_release: str
    last_release: str


@dataclass(frozen=True)
class Regression:
    release: str
    key: str | None  # None: only the total is worse
    before: int
    after: int
    active: bool


@dataclass(frozen=True)
class Returned:
    key: str
    issue: int
    release: str


@dataclass(frozen=True)
class Draft:
    key: str
    label: str
    url: str


@dataclass(frozen=True)
class _Boot:
    at: datetime
    release: str


@dataclass(frozen=True)
class _Seen:
    """`n` occurrences of one signature; a stored error's `at` is the start of its minute."""

    key: str
    at: datetime
    release: str
    n: int
    by_minute: bool
    line: int = 0  # screen errors only (M5); 0 when the page sent none


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds")


def _minute(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(second=0, microsecond=0)


def _key(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:8]


# --------------------------------------------------------------------------- reading


def _boots(conn: sqlite3.Connection) -> list[_Boot]:
    return [
        _Boot(_at(at), str(release))
        for at, release in conn.execute("SELECT started_at, release FROM boots ORDER BY id")
    ]


def _server_keys(conn: sqlite3.Connection) -> dict[int, str]:
    return {
        int(row[0]): _key("server", *map(str, row[1:]))
        for row in conn.execute("SELECT id, type, module, function, area FROM error_signatures")
    }


def _screen_errors(
    conn: sqlite3.Connection, boots: list[_Boot], since: datetime | None = None
) -> list[tuple[str, _Seen]]:
    """Each screen error with its type, oldest first, from `since` on."""
    starts = [boot.at for boot in boots]
    found = []
    for message, line, stamp in conn.execute(
        "SELECT json_extract(payload, '$.message'), json_extract(payload, '$.line'), server_ts"
        " FROM events"
        " WHERE type = 'client_error' AND server_ts >= ? ORDER BY server_ts",
        ("" if since is None else _stamp(since),),
    ):
        # The page sends a plain type name; anything else could be text (prd 8.6).
        name = message if _TYPE_NAME.fullmatch(str(message)) else "error"
        at = _at(stamp)
        n = bisect_right(starts, at)
        release = boots[n - 1].release if n else errors.UNKNOWN
        found.append((name, _Seen(_key("screen", name), at, release, 1, False, line or 0)))
    return found


def stream(conn: sqlite3.Connection) -> list[Bug]:
    """Every signature ever seen, server and screen, oldest first."""
    keys = _server_keys(conn)
    bugs = [
        Bug(
            key=keys[row[0]],
            kind="server",
            type=row[1],
            place=f"{row[2]}.{row[3]}",
            area=row[4],
            line=row[5],
            first_seen=_at(row[6]),
            last_seen=_at(row[7]),
            count=row[8],
            first_release=row[9],
            last_release=row[10],
        )
        for row in conn.execute(
            "SELECT id, type, module, function, area, line, first_seen, last_seen, count,"
            " first_release, last_release FROM error_signatures"
        )
    ]
    screen: dict[str, list[_Seen]] = {}
    for name, seen in _screen_errors(conn, _boots(conn)):
        screen.setdefault(name, []).append(seen)
    bugs += [
        Bug(
            key=seen[0].key,
            kind="screen",
            type=name,
            place=SCREEN,
            area=SCREEN,
            line=next((s.line for s in reversed(seen) if s.line), 0),
            first_seen=seen[0].at,
            last_seen=seen[-1].at,
            count=len(seen),
            first_release=seen[0].release,
            last_release=seen[-1].release,
        )
        for name, seen in screen.items()
    ]
    return sorted(bugs, key=lambda bug: (bug.first_seen, bug.key))


def _occurrences(conn: sqlite3.Connection, boots: list[_Boot], since: datetime) -> list[_Seen]:
    keys = _server_keys(conn)
    stored = [
        _Seen(keys[signature_id], _at(minute), str(release), int(n), by_minute=True)
        for signature_id, minute, release, n in conn.execute(
            "SELECT signature_id, minute, release, n FROM error_counts WHERE minute >= ?",
            (_minute(since).isoformat(timespec="minutes"),),
        )
    ]
    return stored + [seen for _, seen in _screen_errors(conn, boots, since)]


# --------------------------------------------------------------------------- by deploy


def _from(seen: _Seen, boot: _Boot) -> bool:
    """Whether it happened at or after this start. Within the start's own minute, the release
    tells an error of the new version from a last one of the old."""
    if seen.by_minute and seen.at == _minute(boot.at):
        return seen.release == boot.release
    return seen.at >= boot.at


def _by_time(seen: _Seen, at: datetime) -> bool:
    return seen.at >= (_minute(at) if seen.by_minute else at)


def _worse(before: int, after: int) -> bool:
    return after >= before + WORSE_BY and after >= WORSE_TIMES * before


def regressions(conn: sqlite3.Connection, now: datetime, since: datetime) -> list[Regression]:
    """Deploys whose 24 hours after had clearly more errors than the 24 hours before."""
    boots = _boots(conn)
    # The oldest start is no deploy: there is nothing before it to compare with.
    deploys = [
        boot for last, boot in zip(boots, boots[1:], strict=False) if last.release != boot.release
    ]
    judged = [
        (deploy, following)
        for deploy, following in zip(deploys, [*deploys, None][1:], strict=True)
        if deploy.at <= now and deploy.at + DAY > since
    ]
    if not judged:
        return []
    seen = [s for s in _occurrences(conn, boots, judged[0][0].at - DAY) if s.at <= now]
    last_seen: dict[str, datetime] = {bug.key: bug.last_seen for bug in stream(conn)}
    found = []
    for deploy, following in judged:
        before: Counter[str] = Counter()
        after: Counter[str] = Counter()
        for s in seen:
            if _from(s, deploy):
                cut = following is not None and _from(s, following)
                if not cut and not _by_time(s, deploy.at + DAY):
                    after[s.key] += s.n
            elif _by_time(s, deploy.at - DAY):
                before[s.key] += s.n
        worse = [key for key in after if _worse(before[key], after[key])]
        if worse:
            key = max(worse, key=lambda k: (after[k] - before[k], k))
            found.append(
                Regression(deploy.release, key, before[key], after[key], last_seen[key] > now - DAY)
            )
        elif _worse(before.total(), after.total()):
            active = any(at > now - DAY for at in last_seen.values())
            found.append(Regression(deploy.release, None, before.total(), after.total(), active))
    return found


def returned(
    conn: sqlite3.Connection,
    reading: Mapping[str, Any] | None,
    now: datetime,
    since: datetime,
    *,
    read_since: datetime | None = None,
) -> list[Returned]:
    """Signatures seen again after their issue was closed as fixed.

    `read_since` is when the last message's reading was made: an issue closed after it is news,
    also when its bug was last seen before `since`.
    """
    if reading is None:
        return []
    closed: dict[str, Mapping[str, Any]] = {}
    for issue in sorted(reading["closed"], key=lambda i: _at(i["closed_at"])):
        closed[issue["key"]] = issue  # the newest one stays
    still_open = {issue["key"] for issue in reading["open"]}
    newest: dict[str, _Seen] = {}
    earliest = since if read_since is None else min(since, read_since)
    for s in _occurrences(conn, _boots(conn), earliest):
        issue = closed.get(s.key)
        if issue is None or issue["accepted"] or s.key in still_open:
            continue
        closed_at = _at(issue["closed_at"])
        news = s.at > since or (read_since is not None and closed_at > read_since)
        if news and closed_at < s.at <= now:
            if s.key not in newest or s.at >= newest[s.key].at:
                newest[s.key] = s
    return [
        Returned(key, int(closed[key]["issue"]), s.release) for key, s in sorted(newest.items())
    ]


# --------------------------------------------------------------------------- draft issues


def _clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 3] + "..."


def _issue_url(title: str, body: str) -> str:
    query = urlencode({"title": title, "labels": "bug", "body": body})
    return f"https://github.com/{github.REPO}/issues/new?{query}"


def _url(bug: Bug, names_max: int) -> str:
    kind, place, area, release_1, release_2 = (
        _clip(text, names_max)
        for text in (bug.type, bug.place, bug.area, bug.first_release, bug.last_release)
    )
    if bug.kind == "screen":
        title = f"Bug {bug.key}: {kind} on the {SCREEN}"
        idea = f"open the kitchen page in a browser test, do what raises `{kind}`"
        check = "no `client_error` event is sent"
    else:
        title = f"Bug {bug.key}: {kind} in {place}"
        idea = f"make `{place}` meet the case that raises `{kind}`"
        check = "it is handled and nothing new is in `error_signatures`"
    first, last = (f"{at:%Y-%m-%d %H:%M} UTC" for at in (bug.first_seen, bug.last_seen))
    body = (
        f"- Error: `{kind}`\n- Place: `{place}`, area `{area}`, line {bug.line}\n"
        f"- Seen: {bug.count} times, first {first}, last {last}\n"
        f"- Release: first `{release_1}`, last `{release_2}`\n\n"
        f"Failing test first: {idea}, and assert that {check}.\n"
    )
    return _issue_url(title, body)


def _draft(bug: Bug) -> Draft:
    url = next(url for n in (200, 80, 40, 12) if len(url := _url(bug, n)) <= URL_MAX)
    return Draft(bug.key, f"Draft issue {bug.key}", url)


def last_message(conn: sqlite3.Connection, now: datetime) -> datetime | None:
    """When the newest Sunday message with a Health section was sent, before `now`. A run from
    before the first daily row was the cost line alone, and so was one after a crash loop
    (`sent_no_health`), so they told him of no bug."""
    (stamp,) = conn.execute(
        "SELECT MAX(started_at) FROM runs WHERE kind = 'cost_weekly' AND started_at < ?"
        " AND outcome IS NOT 'sent_no_health'"
        " AND started_at >= (SELECT MIN(created_at) FROM health_days)",
        (_stamp(now),),
    ).fetchone()
    return _at(stamp) if stamp else None


def filed(reading: Mapping[str, Any] | None) -> set[str]:
    """Keys of the bugs that have an issue, open or closed."""
    return {i["key"] for part in ("open", "closed") for i in reading[part]} if reading else set()


def drafts(
    conn: sqlite3.Connection, reading: Mapping[str, Any] | None, now: datetime
) -> list[Draft]:
    """A link per bug first seen since the last Sunday message and not filed yet."""
    told = last_message(conn, now)
    has_issue = filed(reading)
    new = [
        bug
        for bug in stream(conn)
        if bug.first_seen <= now
        and (told is None or bug.first_seen > told)
        and bug.key not in has_issue
    ]
    return [_draft(bug) for bug in sorted(new, key=lambda bug: (-bug.count, bug.key))]


def problem_draft(
    at: datetime,
    release: str,
    last_actions: Sequence[str],
    kitchen_seen_at: datetime | None,
    open_alerts: Sequence[str],
) -> Draft:
    """The issue behind the Report a problem button (M5, tech-design 11.8).

    Its title has no `Bug <key>`: it is an open bug that matches no signature.
    """

    def url(shown: int) -> str:
        kinds = [f"`{kind}`" for kind in open_alerts[:shown]]
        if shown < len(open_alerts):
            kinds.append(f"{len(open_alerts) - shown} more")
        seen = f"{kitchen_seen_at:%Y-%m-%d %H:%M} UTC" if kitchen_seen_at else "never"
        body = (
            "What went wrong: \n\n"
            f"- Reported: {when}\n- Release: `{release}`\n"
            f"- Last bot actions, newest first: {_codes(last_actions)}\n"
            f"- Kitchen screen last seen: {seen}\n"
            f"- Open alerts: {', '.join(kinds) or 'none'}\n"
        )
        return _issue_url(f"Problem reported {when}", body)

    when = f"{at.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
    kitchen_seen_at = kitchen_seen_at and kitchen_seen_at.astimezone(UTC)
    shown = len(open_alerts)
    while shown and len(url(shown)) > URL_MAX:
        shown -= 1
    return Draft("", "Draft issue", url(shown))


def _codes(codes: Sequence[str]) -> str:
    return ", ".join(f"`{code}`" for code in codes) or "none"

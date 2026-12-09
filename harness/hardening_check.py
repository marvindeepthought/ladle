"""H10 monthly hardening check (issue #9).

Reads the public repo's hardening settings through the GitHub REST API and opens one
issue for Kirushanth when any of them is off, expiring within 30 days, or unreadable.

Checks (specs/gates.md, "Public repo hardening"):
- secret_scanning: secret scanning is on.
- push_protection: secret scanning push protection is on.
- ruleset: the default branch carries the rules of `protect-main`: changes only by PR,
  the `checks` status check required, no deletion, no force-push, linear history.
  The required approval count is not checked (0 by design, 9 Dec).
- interaction_limit: "collaborators_only", with at least 30 days left.

A check the token cannot read is "unchecked", never "pass". The default GITHUB_TOKEN is
not an admin token, so push protection (and usually the interaction limit) will be
"unchecked" in CI; the issue then asks for a check by hand.

Run in CI: `python harness/hardening_check.py` with GITHUB_TOKEN and GITHUB_REPOSITORY set.
`--dry-run` prints the results and the issue it would open, and posts nothing.
Stdlib only, so the workflow needs no install step.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

Status = Literal["pass", "fail", "unchecked"]
Get = Callable[[str], tuple[int, Any]]
Post = Callable[[str, Any], tuple[int, Any]]

API = "https://api.github.com"
OWNER_LOGIN = "marvindeepthought"
ISSUE_TITLE = "Monthly hardening check needs attention"
MIN_DAYS_LEFT = 30
REQUIRED_RULES = (
    "pull_request",
    "required_status_checks",
    "deletion",
    "non_fast_forward",
    "required_linear_history",
)
REQUIRED_CHECK = "checks"

HOW_TO_FIX = {
    "secret_scanning": "Settings → Advanced Security → Secret Protection: on.",
    "push_protection": "Settings → Advanced Security → Push protection: on.",
    "ruleset": (
        "Settings → Rules → protect-main: Active, target the default branch, with "
        "require a pull request, require status check `checks`, block force pushes, "
        "restrict deletions and require linear history."
    ),
    "interaction_limit": (
        "Settings → Moderation options → Interaction limits: limit to prior "
        "collaborators (renew it; the limit expires)."
    ),
}


@dataclass(frozen=True)
class Result:
    name: str
    status: Status
    detail: str


def _message(body: Any) -> str:
    msg = body.get("message") if isinstance(body, dict) else None
    return msg if isinstance(msg, str) else ""


def _unreadable(what: str, code: int, body: Any) -> str:
    msg = _message(body)
    return f"could not read {what}: HTTP {code}" + (f" ({msg})" if msg else "")


def _security_status(repo_body: Any, key: str) -> str | None:
    """'enabled'/'disabled' from security_and_analysis, or None if the token can't see it."""
    if not isinstance(repo_body, dict):
        return None
    saa = repo_body.get("security_and_analysis")
    if not isinstance(saa, dict):
        return None
    entry = saa.get(key)
    if isinstance(entry, dict) and entry.get("status") in ("enabled", "disabled"):
        return str(entry["status"])
    return None


def check_secret_scanning(get: Get, repo: str, repo_reply: tuple[int, Any]) -> Result:
    name = "secret_scanning"
    code, body = repo_reply
    status = _security_status(body, "secret_scanning") if code == 200 else None
    if status == "enabled":
        return Result(name, "pass", "secret scanning is enabled")
    if status == "disabled":
        return Result(name, "fail", "secret scanning is disabled")
    # Not visible to this token: the alerts endpoint answers 404 "disabled" when it is off.
    a_code, a_body = get(f"/repos/{repo}/secret-scanning/alerts?per_page=1")
    if a_code == 200:
        return Result(name, "pass", "secret scanning alerts are readable, so it is enabled")
    if a_code == 404 and "disabled" in _message(a_body).lower():
        return Result(name, "fail", f"secret scanning is disabled ({_message(a_body)})")
    return Result(name, "unchecked", _unreadable("secret scanning alerts", a_code, a_body))


def check_push_protection(repo_reply: tuple[int, Any]) -> Result:
    name = "push_protection"
    code, body = repo_reply
    if code != 200:
        return Result(name, "unchecked", _unreadable("repo settings", code, body))
    status = _security_status(body, "secret_scanning_push_protection")
    if status == "enabled":
        return Result(name, "pass", "push protection is enabled")
    if status == "disabled":
        return Result(name, "fail", "push protection is disabled")
    return Result(
        name, "unchecked", "push protection is not visible to this token (needs admin read)"
    )


def check_ruleset(get: Get, repo: str, repo_reply: tuple[int, Any]) -> Result:
    name = "ruleset"
    code, body = repo_reply
    if code != 200 or not isinstance(body, dict) or not body.get("default_branch"):
        return Result(name, "unchecked", _unreadable("the default branch", code, body))
    branch = str(body["default_branch"])
    r_code, rules = get(f"/repos/{repo}/rules/branches/{branch}")
    if r_code != 200 or not isinstance(rules, list):
        return Result(name, "unchecked", _unreadable(f"rules on {branch}", r_code, rules))
    types = {r.get("type") for r in rules if isinstance(r, dict)}
    problems = [f"missing rule {t}" for t in REQUIRED_RULES if t not in types]
    if "required_status_checks" in types:
        contexts = {
            c.get("context")
            for r in rules
            if isinstance(r, dict) and r.get("type") == "required_status_checks"
            for c in (r.get("parameters") or {}).get("required_status_checks") or []
            if isinstance(c, dict)
        }
        if REQUIRED_CHECK not in contexts:
            problems.append(f"status check `{REQUIRED_CHECK}` is not required")
    if problems:
        return Result(name, "fail", f"{branch}: " + "; ".join(problems))
    return Result(name, "pass", f"{branch}: all required rules active")


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def check_interaction_limit(get: Get, repo: str, now: datetime) -> Result:
    name = "interaction_limit"
    code, body = get(f"/repos/{repo}/interaction-limits")
    if code != 200 or not isinstance(body, dict):
        return Result(name, "unchecked", _unreadable("interaction limits", code, body))
    limit = body.get("limit")
    if not limit:
        return Result(name, "fail", "no interaction limit is set")
    if limit != "collaborators_only":
        return Result(name, "fail", f"interaction limit is {limit}, not collaborators_only")
    expires = _parse_time(body.get("expires_at"))
    if expires is None:
        return Result(name, "unchecked", "interaction limit has no readable expires_at")
    left = expires - now
    if left < timedelta(days=MIN_DAYS_LEFT):
        return Result(
            name,
            "fail",
            f"interaction limit expires {expires:%Y-%m-%d} "
            f"({left.days} days left, needs {MIN_DAYS_LEFT})",
        )
    return Result(name, "pass", f"collaborators_only until {expires:%Y-%m-%d}")


def run_checks(get: Get, repo: str, now: datetime) -> list[Result]:
    repo_reply = get(f"/repos/{repo}")
    return [
        check_secret_scanning(get, repo, repo_reply),
        check_push_protection(repo_reply),
        check_ruleset(get, repo, repo_reply),
        check_interaction_limit(get, repo, now),
    ]


def render_issue(results: list[Result], now: datetime) -> dict[str, Any]:
    rows = "\n".join(f"| {r.name} | {r.status} | {r.detail} |" for r in results)
    fixes = "\n".join(
        f"- **{r.name}** ({r.status}): {HOW_TO_FIX[r.name]}" for r in results if r.status != "pass"
    )
    body = (
        f"Monthly hardening check, {now:%Y-%m-%d}. "
        "`unchecked` means the workflow token could not read the setting, so check it by hand.\n\n"
        f"| check | status | detail |\n| --- | --- | --- |\n{rows}\n\n"
        f"What to do:\n{fixes}\n\n"
        "Close this issue once fixed. Opened by `.github/workflows/hardening.yml` (H10)."
    )
    return {"title": ISSUE_TITLE, "body": body, "assignees": [OWNER_LOGIN]}


def _open_issue_exists(get: Get, repo: str) -> bool:
    for page in range(1, 11):  # up to 1,000 open issues and PRs
        code, issues = get(f"/repos/{repo}/issues?state=open&per_page=100&page={page}")
        if code != 200 or not isinstance(issues, list):
            return False  # can't tell; opening a duplicate is safer than staying silent
        if any(isinstance(i, dict) and i.get("title") == ISSUE_TITLE for i in issues):
            return True
        if len(issues) < 100:
            return False
    return False


def main(get: Get, post: Post, repo: str, now: datetime) -> int:
    results = run_checks(get, repo, now)
    for r in results:
        print(f"{r.name}: {r.status}: {r.detail}")
    failed = any(r.status == "fail" for r in results)
    if all(r.status == "pass" for r in results):
        print("all hardening checks passed")
        return 0
    if _open_issue_exists(get, repo):
        print(f"an open issue titled {ISSUE_TITLE!r} already exists; not opening another")
        return 1 if failed else 0
    code, body = post(f"/repos/{repo}/issues", render_issue(results, now))
    if code not in (200, 201):
        print(f"could not open issue: HTTP {code} {_message(body)}", file=sys.stderr)
        return 1
    url = body.get("html_url", "") if isinstance(body, dict) else ""
    print(f"opened issue {url}")
    return 1 if failed else 0


def _request(token: str, method: str, path: str, payload: Any = None) -> tuple[int, Any]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(  # noqa: S310 - fixed https API host below
        API + path,
        data=data,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ladle-hardening-check",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - https only
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as err:
        raw = err.read()
        try:
            return err.code, json.loads(raw) if raw else None
        except ValueError:
            return err.code, None


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--dry-run", action="store_true", help="print, open no issue")
    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN", "")
    if not args.repo or not token:
        print("GITHUB_TOKEN and GITHUB_REPOSITORY (or --repo) are required", file=sys.stderr)
        return 2

    def get(path: str) -> tuple[int, Any]:
        return _request(token, "GET", path)

    def post(path: str, payload: Any) -> tuple[int, Any]:
        if args.dry_run:
            print(f"[dry run] would POST {path}:\n{json.dumps(payload, indent=2)}")
            return 201, {}
        return _request(token, "POST", path, payload)

    return main(get, post, args.repo, datetime.now(UTC))


if __name__ == "__main__":
    sys.exit(_cli())

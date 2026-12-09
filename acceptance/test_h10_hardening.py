"""H10 Monthly hardening check (issue #9).

Criterion H10: a scheduled workflow, on the 1st of the month, reads repo settings via the
API and opens an issue to Kirushanth if secret scanning, push protection, the ruleset or
the interaction limit is off or expires within 30 days.

The module under test is loaded by file path so these tests fail while
`harness/hardening_check.py` does not exist. Every GitHub call is an in-process fake;
the network is blocked for the whole module. All data is synthetic.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import socket
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "harness" / "hardening_check.py"
WORKFLOW = ROOT / ".github" / "workflows" / "hardening.yml"

REPO = "example-owner/example-repo"
OWNER_LOGIN = "marvindeepthought"
NOW = datetime(2027, 1, 1, 6, 0, tzinfo=UTC)
CHECK_NAMES = {"secret_scanning", "push_protection", "ruleset", "interaction_limit"}
REQUIRED_RULES = (
    "deletion",
    "non_fast_forward",
    "pull_request",
    "required_linear_history",
    "required_status_checks",
)


# --------------------------------------------------------------------------- helpers


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("H10 test tried to use the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture(scope="module")
def hc() -> ModuleType:
    if not SCRIPT.is_file():
        pytest.fail(f"H10 not built: {SCRIPT.relative_to(ROOT)} is missing")
    spec = importlib.util.spec_from_file_location("ladle_h10_hardening_check", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def good_rules() -> list[dict[str, Any]]:
    return [
        {"type": "deletion"},
        {"type": "non_fast_forward"},
        {
            "type": "pull_request",
            "parameters": {
                "required_approving_review_count": 0,
                "dismiss_stale_reviews_on_push": False,
                "require_code_owner_review": False,
                "require_last_push_approval": False,
                "required_review_thread_resolution": False,
            },
        },
        {"type": "required_linear_history"},
        {
            "type": "required_status_checks",
            "parameters": {
                "strict_required_status_checks_policy": False,
                "required_status_checks": [{"context": "checks"}],
            },
        },
    ]


def good_state(default_branch: str = "main") -> dict[str, tuple[int, Any]]:
    """Route table for a fully hardened repo. Keys are paths without query strings."""
    return {
        f"/repos/{REPO}": (
            200,
            {
                "full_name": REPO,
                "default_branch": default_branch,
                "security_and_analysis": {
                    "secret_scanning": {"status": "enabled"},
                    "secret_scanning_push_protection": {"status": "enabled"},
                },
            },
        ),
        f"/repos/{REPO}/secret-scanning/alerts": (200, []),
        f"/repos/{REPO}/rules/branches/{default_branch}": (200, good_rules()),
        f"/repos/{REPO}/interaction-limits": (
            200,
            {
                "limit": "collaborators_only",
                "origin": "repository",
                "expires_at": iso(NOW + timedelta(days=150)),
            },
        ),
        f"/repos/{REPO}/issues": (200, []),
    }


class FakeGitHub:
    def __init__(self, routes: dict[str, tuple[int, Any]]) -> None:
        self.routes = routes
        self.gets: list[str] = []
        self.posts: list[tuple[str, Any]] = []

    def get(self, path: str) -> tuple[int, Any]:
        self.gets.append(path)
        bare = path.split("?", 1)[0]
        return self.routes.get(bare, (404, {"message": "Not Found"}))

    def post(self, path: str, payload: Any) -> tuple[int, Any]:
        self.posts.append((path, payload))
        return (201, {"number": 1000 + len(self.posts), "html_url": "https://example.invalid/i"})


def results_by_name(hc: ModuleType, routes: dict[str, tuple[int, Any]]) -> dict[str, Any]:
    results = list(hc.run_checks(FakeGitHub(routes).get, REPO, NOW))
    names = [r.name for r in results]
    assert sorted(names) == sorted(CHECK_NAMES), names
    for r in results:
        assert r.status in {"pass", "fail", "unchecked"}, (r.name, r.status)
        assert isinstance(r.detail, str)
    return {r.name: r for r in results}


def with_route(routes: dict[str, tuple[int, Any]], path: str, value: tuple[int, Any]) -> Any:
    routes = dict(routes)
    routes[path] = value
    return routes


def hidden_security(routes: dict[str, tuple[int, Any]]) -> dict[str, tuple[int, Any]]:
    """Simulate the non-admin GITHUB_TOKEN: security_and_analysis is not returned."""
    status, body = routes[f"/repos/{REPO}"]
    body = {k: v for k, v in body.items() if k != "security_and_analysis"}
    return with_route(routes, f"/repos/{REPO}", (status, body))


# --------------------------------------------------------------------- run_checks


def test_h10_all_hardened_passes_every_check(hc: ModuleType) -> None:
    res = results_by_name(hc, good_state())
    assert {n: r.status for n, r in res.items()} == dict.fromkeys(CHECK_NAMES, "pass")


def test_h10_secret_scanning_disabled_fails(hc: ModuleType) -> None:
    routes = good_state()
    routes[f"/repos/{REPO}"][1]["security_and_analysis"]["secret_scanning"]["status"] = "disabled"
    res = results_by_name(hc, routes)
    assert res["secret_scanning"].status == "fail"
    assert res["push_protection"].status == "pass"


def test_h10_push_protection_disabled_fails(hc: ModuleType) -> None:
    routes = good_state()
    saa = routes[f"/repos/{REPO}"][1]["security_and_analysis"]
    saa["secret_scanning_push_protection"]["status"] = "disabled"
    res = results_by_name(hc, routes)
    assert res["push_protection"].status == "fail"
    assert res["secret_scanning"].status == "pass"


@pytest.mark.parametrize("shape", ["absent", "null"])
def test_h10_hidden_security_uses_alerts_endpoint_when_on(hc: ModuleType, shape: str) -> None:
    routes = hidden_security(good_state())
    if shape == "null":
        routes[f"/repos/{REPO}"][1]["security_and_analysis"] = None
    res = results_by_name(hc, routes)
    assert res["secret_scanning"].status == "pass"
    # Push protection cannot be seen with a non-admin token: never "pass".
    assert res["push_protection"].status == "unchecked"


def test_h10_hidden_security_alerts_404_disabled_fails(hc: ModuleType) -> None:
    routes = hidden_security(good_state())
    routes[f"/repos/{REPO}/secret-scanning/alerts"] = (
        404,
        {"message": "Secret scanning is disabled on this repository."},
    )
    res = results_by_name(hc, routes)
    assert res["secret_scanning"].status == "fail"
    assert res["push_protection"].status == "unchecked"


@pytest.mark.parametrize(
    "reply",
    [
        (404, {"message": "Not Found"}),
        (403, {"message": "Resource not accessible by integration"}),
        (401, {"message": "Bad credentials"}),
        (500, {"message": "Server Error"}),
    ],
)
def test_h10_hidden_security_alerts_unreadable_is_unchecked(
    hc: ModuleType, reply: tuple[int, Any]
) -> None:
    routes = hidden_security(good_state())
    routes[f"/repos/{REPO}/secret-scanning/alerts"] = reply
    res = results_by_name(hc, routes)
    assert res["secret_scanning"].status == "unchecked"
    if reply[0] not in (403, 404):
        assert str(reply[0]) in res["secret_scanning"].detail


@pytest.mark.parametrize("missing", REQUIRED_RULES)
def test_h10_ruleset_missing_rule_fails_and_names_it(hc: ModuleType, missing: str) -> None:
    rules = [r for r in good_rules() if r["type"] != missing]
    routes = with_route(good_state(), f"/repos/{REPO}/rules/branches/main", (200, rules))
    res = results_by_name(hc, routes)
    assert res["ruleset"].status == "fail"
    assert missing in res["ruleset"].detail


def test_h10_ruleset_without_checks_context_fails(hc: ModuleType) -> None:
    rules = good_rules()
    rules[-1]["parameters"]["required_status_checks"] = [{"context": "lint-only"}]
    routes = with_route(good_state(), f"/repos/{REPO}/rules/branches/main", (200, rules))
    res = results_by_name(hc, routes)
    assert res["ruleset"].status == "fail"
    assert "checks" in res["ruleset"].detail


def test_h10_ruleset_empty_fails(hc: ModuleType) -> None:
    routes = with_route(good_state(), f"/repos/{REPO}/rules/branches/main", (200, []))
    res = results_by_name(hc, routes)
    assert res["ruleset"].status == "fail"


def test_h10_ruleset_ignores_approval_count(hc: ModuleType) -> None:
    # Zero required approvals is the design for now; it must not fail the check.
    rules = good_rules()
    rules[2]["parameters"]["required_approving_review_count"] = 0
    routes = with_route(good_state(), f"/repos/{REPO}/rules/branches/main", (200, rules))
    assert results_by_name(hc, routes)["ruleset"].status == "pass"


def test_h10_ruleset_reads_the_default_branch(hc: ModuleType) -> None:
    routes = good_state(default_branch="trunk")
    assert results_by_name(hc, routes)["ruleset"].status == "pass"
    # Same repo, but the only good rules sit on a branch that is not the default.
    routes = good_state(default_branch="trunk")
    routes[f"/repos/{REPO}/rules/branches/main"] = routes.pop(f"/repos/{REPO}/rules/branches/trunk")
    routes[f"/repos/{REPO}/rules/branches/trunk"] = (200, [])
    assert results_by_name(hc, routes)["ruleset"].status == "fail"


@pytest.mark.parametrize("code", [401, 403, 500, 502])
def test_h10_ruleset_unreadable_is_unchecked(hc: ModuleType, code: int) -> None:
    routes = with_route(
        good_state(), f"/repos/{REPO}/rules/branches/main", (code, {"message": "x"})
    )
    res = results_by_name(hc, routes)
    assert res["ruleset"].status == "unchecked"
    assert str(code) in res["ruleset"].detail


def test_h10_interaction_limit_none_fails(hc: ModuleType) -> None:
    routes = with_route(good_state(), f"/repos/{REPO}/interaction-limits", (200, {}))
    assert results_by_name(hc, routes)["interaction_limit"].status == "fail"


@pytest.mark.parametrize("limit", ["existing_users", "contributors_only"])
def test_h10_interaction_limit_weaker_than_collaborators_fails(hc: ModuleType, limit: str) -> None:
    body = {"limit": limit, "origin": "repository", "expires_at": iso(NOW + timedelta(days=150))}
    routes = with_route(good_state(), f"/repos/{REPO}/interaction-limits", (200, body))
    assert results_by_name(hc, routes)["interaction_limit"].status == "fail"


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (timedelta(days=30), "pass"),
        (timedelta(days=31), "pass"),
        (timedelta(days=29, hours=23), "fail"),
        (timedelta(days=5), "fail"),
        (timedelta(days=-1), "fail"),
    ],
)
def test_h10_interaction_limit_expiring_within_30_days_fails(
    hc: ModuleType, delta: timedelta, expected: str
) -> None:
    body = {"limit": "collaborators_only", "origin": "repository", "expires_at": iso(NOW + delta)}
    routes = with_route(good_state(), f"/repos/{REPO}/interaction-limits", (200, body))
    result = results_by_name(hc, routes)["interaction_limit"]
    assert result.status == expected
    if expected == "fail":
        assert "expir" in result.detail.lower()


@pytest.mark.parametrize("code", [403, 404])
def test_h10_interaction_limit_unreadable_is_unchecked(hc: ModuleType, code: int) -> None:
    routes = with_route(good_state(), f"/repos/{REPO}/interaction-limits", (code, {"message": "x"}))
    assert results_by_name(hc, routes)["interaction_limit"].status == "unchecked"


@pytest.mark.parametrize("code", [401, 500, 503])
def test_h10_interaction_limit_unknown_code_is_unchecked(hc: ModuleType, code: int) -> None:
    routes = with_route(good_state(), f"/repos/{REPO}/interaction-limits", (code, {"message": "x"}))
    result = results_by_name(hc, routes)["interaction_limit"]
    assert result.status == "unchecked"
    assert str(code) in result.detail


def test_h10_repo_unreadable_is_never_pass(hc: ModuleType) -> None:
    routes = with_route(good_state(), f"/repos/{REPO}", (500, {"message": "Server Error"}))
    routes[f"/repos/{REPO}/secret-scanning/alerts"] = (500, {"message": "Server Error"})
    res = results_by_name(hc, routes)
    for name in ("secret_scanning", "push_protection", "ruleset"):
        assert res[name].status == "unchecked", name
    assert "500" in res["push_protection"].detail


def test_h10_nothing_readable_is_never_pass(hc: ModuleType) -> None:
    routes: dict[str, tuple[int, Any]] = {}  # every GET returns 404 Not Found
    res = results_by_name(hc, routes)
    assert all(r.status != "pass" for r in res.values()), {n: r.status for n, r in res.items()}


# --------------------------------------------------------------------------- main


def failing_state() -> dict[str, tuple[int, Any]]:
    return with_route(good_state(), f"/repos/{REPO}/interaction-limits", (200, {}))


def test_h10_main_all_pass_opens_no_issue(hc: ModuleType) -> None:
    gh = FakeGitHub(good_state())
    assert hc.main(gh.get, gh.post, REPO, NOW) == 0
    assert gh.posts == []


def test_h10_main_fail_opens_one_issue_to_kirushanth(hc: ModuleType) -> None:
    gh = FakeGitHub(failing_state())
    assert hc.main(gh.get, gh.post, REPO, NOW) == 1
    assert len(gh.posts) == 1
    path, payload = gh.posts[0]
    assert path == f"/repos/{REPO}/issues"
    assert payload["assignees"] == [OWNER_LOGIN]
    assert isinstance(payload["title"], str) and payload["title"].strip()
    body = payload["body"]
    results = hc.run_checks(FakeGitHub(failing_state()).get, REPO, NOW)
    for r in results:
        assert r.name in body
        assert r.status in body
        if r.detail:
            assert r.detail in body


def test_h10_main_unchecked_only_opens_issue_and_returns_0(hc: ModuleType) -> None:
    routes = with_route(good_state(), f"/repos/{REPO}/interaction-limits", (403, {"message": "x"}))
    gh = FakeGitHub(routes)
    assert hc.main(gh.get, gh.post, REPO, NOW) == 0
    assert len(gh.posts) == 1
    assert gh.posts[0][1]["assignees"] == [OWNER_LOGIN]
    assert "unchecked" in gh.posts[0][1]["body"]


def _title_for(hc: ModuleType, routes: dict[str, tuple[int, Any]]) -> str:
    gh = FakeGitHub(routes)
    hc.main(gh.get, gh.post, REPO, NOW)
    assert len(gh.posts) == 1
    title: str = gh.posts[0][1]["title"]
    return title


def test_h10_main_skips_duplicate_open_issue(hc: ModuleType) -> None:
    title = _title_for(hc, failing_state())
    routes = failing_state()
    routes[f"/repos/{REPO}/issues"] = (
        200,
        [{"number": 7, "state": "open", "title": title, "user": {"login": "github-actions[bot]"}}],
    )
    gh = FakeGitHub(routes)
    assert hc.main(gh.get, gh.post, REPO, NOW) == 1
    assert gh.posts == []
    assert any(
        p.split("?", 1)[0] == f"/repos/{REPO}/issues" and "state=open" in p for p in gh.gets
    ), gh.gets


def test_h10_main_other_open_issues_do_not_block(hc: ModuleType) -> None:
    routes = failing_state()
    routes[f"/repos/{REPO}/issues"] = (
        200,
        [{"number": 3, "state": "open", "title": "Something unrelated", "user": {"login": "x"}}],
    )
    gh = FakeGitHub(routes)
    assert hc.main(gh.get, gh.post, REPO, NOW) == 1
    assert len(gh.posts) == 1


# ----------------------------------------------------------------- script and workflow


def test_h10_script_is_stdlib_only() -> None:
    assert SCRIPT.is_file(), f"H10 not built: {SCRIPT.relative_to(ROOT)} is missing"
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    third_party: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mods = [node.module]
        else:
            continue
        third_party += [m for m in mods if m.split(".")[0] not in sys.stdlib_module_names]
    assert third_party == [], third_party


@pytest.fixture
def workflow() -> str:
    if not WORKFLOW.is_file():
        pytest.fail(f"H10 not built: {WORKFLOW.relative_to(ROOT)} is missing")
    return WORKFLOW.read_text(encoding="utf-8")


def _uncommented(text: str) -> Iterator[str]:
    for line in text.splitlines():
        stripped = line.split("#", 1)[0].rstrip() if not line.lstrip().startswith("#") else ""
        if stripped.strip():
            yield stripped


def test_h10_workflow_runs_monthly_on_day_1(workflow: str) -> None:
    crons = re.findall(r"""cron:\s*['"]([^'"]+)['"]""", workflow)
    assert crons, "no schedule cron"
    for cron in crons:
        fields = cron.split()
        assert len(fields) == 5, cron
        assert fields[2] == "1", f"day-of-month must be 1: {cron}"
        assert fields[3] == "*", f"must run every month: {cron}"
    assert re.search(r"^\s*schedule:", workflow, re.M)
    assert re.search(r"^\s*workflow_dispatch:", workflow, re.M)
    assert "pull_request_target" not in workflow


def test_h10_workflow_permissions_issues_write_only(workflow: str) -> None:
    lines = list(_uncommented(workflow))
    writes = [m.group(1) for ln in lines if (m := re.match(r"^\s*([a-z-]+):\s*write\s*$", ln))]
    assert "issues" in writes
    assert set(writes) == {"issues"}, writes
    assert not any(re.search(r"write-all", ln) for ln in lines)
    assert re.search(r"^\s*permissions:", workflow, re.M)


def test_h10_workflow_uses_only_github_actions_and_runs_script(workflow: str) -> None:
    uses = re.findall(r"^\s*-?\s*uses:\s*['\"]?([^\s'\"]+)", workflow, re.M)
    assert all(u.startswith("actions/") for u in uses), uses
    assert "harness/hardening_check.py" in workflow

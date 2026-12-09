"""No-network pytest plugin (issue H7, criterion B8; tech-design 12).

Loaded for every pytest run from the root `conftest.py`. At session start it:

1. clears API keys, tokens and proxy variables from the environment, so code under test
   cannot find a real credential or route;
2. installs a Python audit hook that refuses every DNS lookup, connect and send to a host
   that is not this machine. Audit hooks fire inside the C-level socket calls, so a library
   cannot get around the block by holding its own reference to `socket.connect`.

Every refused call is recorded. The test that made it fails, naming the host, even if the
code under test caught the error (a retry loop that logs and carries on). A call made
outside any test (at import or collection) fails the whole run. Calls to localhost,
loopback and unspecified addresses (0.0.0.0, ::) and Unix sockets are allowed.

Audit hooks cannot be removed, so there is no opt-out: nothing in CI may use the network.
"""

from __future__ import annotations

import ipaddress
import os
import re
import sys
from collections.abc import Generator
from dataclasses import dataclass
from typing import Any

import pytest

_LOCAL_NAMES = {"", "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}

# Environment variables removed at session start (tech-design 12).
_PROXY_VARS = {"http_proxy", "https_proxy", "all_proxy", "no_proxy", "ftp_proxy", "socks_proxy"}
_SECRET_NAME = re.compile(r"(API_?KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)", re.IGNORECASE)
_SECRET_PREFIXES = ("ANTHROPIC", "TELEGRAM", "LADLE_TEST_", "FLY_")


class NetworkBlockedError(OSError):
    """Raised in place of a real network call during tests."""


@dataclass(frozen=True)
class BlockedCall:
    event: str
    host: str
    where: str  # test node id and phase, or "outside any test"


_blocked: list[BlockedCall] = []
_where = "outside any test"
_installed = False
_reported = 0  # calls in _blocked already reported against a test phase


def is_local_host(host: object) -> bool:
    """True when `host` names this machine (or nothing at all)."""
    if host is None:
        return True
    if isinstance(host, bytes | bytearray):
        host = bytes(host).decode("ascii", errors="replace")
    if not isinstance(host, str):
        return False
    name = host.strip().strip("[]").lower().rstrip(".")
    if name in _LOCAL_NAMES or name.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(name.split("%", 1)[0])
    except ValueError:
        return False
    return addr.is_loopback or addr.is_unspecified


def _host_of(event: str, args: tuple[Any, ...]) -> object | None:
    """The host a socket audit event is about, or None when the event is not a network call."""
    if event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
        host: object = args[0]
        return host
    if event == "socket.getnameinfo":
        sockaddr = args[0]
        return sockaddr[0] if isinstance(sockaddr, tuple) and sockaddr else None
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
        address = args[1] if len(args) > 1 else None
        if isinstance(address, tuple) and address:
            target: object = address[0]
            return target
        return None  # Unix socket path or no address: never leaves the machine
    return None


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if not event.startswith("socket."):
        return
    host = _host_of(event, args)
    if host is None or is_local_host(host):
        return
    shown = host.decode("ascii", "replace") if isinstance(host, bytes | bytearray) else str(host)
    _blocked.append(BlockedCall(event, shown, _where))
    raise NetworkBlockedError(f"no-network plugin blocked a call to {shown} ({event})")


def _clear_environment() -> list[str]:
    removed = []
    for name in list(os.environ):
        if (
            name.lower() in _PROXY_VARS
            or _SECRET_NAME.search(name)
            or name.upper().startswith(_SECRET_PREFIXES)
        ):
            del os.environ[name]
            removed.append(name)
    return removed


def _describe(calls: list[BlockedCall]) -> str:
    hosts = sorted({c.host for c in calls})
    lines = [f"no-network: blocked call(s) to {', '.join(hosts)}"]
    lines += [f"  {c.host} ({c.event}) in {c.where}" for c in calls]
    return "\n".join(lines)


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    global _installed
    _clear_environment()
    if not _installed:
        sys.addaudithook(_audit)
        _installed = True


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Generator[None, None, None]:
    global _where
    _where = item.nodeid
    try:
        yield
    finally:
        _where = "outside any test"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, Any, None]:
    global _reported
    outcome = yield
    report: pytest.TestReport = outcome.get_result()
    mine = [c for c in _blocked[_reported:] if c.where == item.nodeid]
    _reported = len(_blocked)
    if not mine:
        return
    message = _describe(mine) + f"\n  phase: {call.when}"
    report.sections.append(("no-network", message))
    if not report.failed:
        report.outcome = "failed"
        report.longrepr = message


def pytest_terminal_summary(terminalreporter: Any) -> None:
    if _blocked:
        terminalreporter.section("no-network", sep="=", red=True, bold=True)
        terminalreporter.line(_describe(_blocked), red=True)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if _blocked and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED

"""Synthetic probe tests for acceptance B8. Run only by acceptance/test_b8_no_network.py.

The file name does not match `test_*.py`, so the normal pytest run never collects it; the
B8 acceptance test runs it in a child pytest process, one test at a time.

Each probe first installs a last-resort audit hook (the "failsafe"). Audit hooks run inside
the real C-level socket call, after any Python-level block and after any audit hook added
earlier (for example at session start), so a working no-network plugin always acts first.
If the failsafe fires, nothing blocked the call: it stops the call before any packet leaves,
writes a marker file and raises a message that does not contain the host name, so the B8
test can tell "blocked by the plugin" from "stopped by the failsafe".

The target host comes from the environment so the host name never appears in this source
(pytest prints source lines in tracebacks; the B8 check needs the plugin to name the host).
"""

import os
import socket
import sys
import urllib.request
from typing import Any

_LOCAL_HOSTS = {None, "", "localhost", "127.0.0.1", "::1", b"localhost", b"127.0.0.1"}


def _install_failsafe() -> None:
    marker = os.environ["LADLE_B8_FAILSAFE_MARKER"]

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if event == "socket.getaddrinfo":
            host = args[0]
        elif event == "socket.gethostbyname":
            host = args[0]
        elif event == "socket.connect":
            address = args[1]
            if not isinstance(address, tuple):
                return  # AF_UNIX path: never leaves the machine
            host = address[0]
        else:
            return
        if host in _LOCAL_HOSTS:
            return
        with open(marker, "a", encoding="utf-8") as fh:
            fh.write(f"{event}\n")
        raise ConnectionRefusedError("LADLE_B8_FAILSAFE: real network call was not blocked")

    sys.addaudithook(hook)


def _host() -> str:
    return os.environ["LADLE_B8_HOST"]


def test_probe_clean() -> None:
    """No network call at all: the run must pass (the plugin must not break normal tests)."""
    _install_failsafe()
    assert sum([1, 2]) == 3


def test_probe_socket() -> None:
    """A raw TCP connection to the host on 443."""
    _install_failsafe()
    conn = socket.create_connection((_host(), 443), timeout=5)
    conn.close()


def test_probe_urllib() -> None:
    """An HTTPS request to the host, as an SDK or client library would make."""
    _install_failsafe()
    url = "https://" + _host() + "/"
    with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310
        resp.read()


def test_probe_swallowed() -> None:
    """Code under test that catches the error (a retry loop that logs and carries on).

    The test body itself passes; the run must still fail because a call was attempted.
    """
    _install_failsafe()
    try:
        conn = socket.create_connection((_host(), 443), timeout=5)
        conn.close()
    except Exception:  # noqa: S110
        pass

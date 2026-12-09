"""B8 (issue H7, no-network test plugin).

prd 12 B8: "the Telegram client is mocked in CI; a test fails if any call reaches
api.telegram.org." Issue H7: "a test that calls api.telegram.org or api.anthropic.com fails the
run, host named." tech-design 12: "A pytest plugin blocks sockets at session start ...; any
blocked call fails the run."

How this checks it, black-box: a child pytest process runs one synthetic probe test from
`acceptance/fixtures/b8/probe_network.py`, from the repo root with the repo's own pytest
configuration, so the plugin is active however it is registered (root or acceptance conftest,
`addopts`, or a `pytest11` entry point). For each probe the run must:

1. never reach the real network: the probe's last-resort failsafe hook must not fire (if it
   fires, nothing blocked the call; the failsafe stops it before any packet leaves, so this
   test itself never touches the network);
2. fail (non-zero exit that is not a usage or collection error), even when the code under test
   swallows the error;
3. name the blocked host in its output.

A clean probe with no network call must still pass, so the plugin cannot pass B8 by failing
every run.

A DNS lookup of the host counts as a call: the failsafe fires on `socket.getaddrinfo` too.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PROBE = Path("acceptance") / "fixtures" / "b8" / "probe_network.py"

TELEGRAM = "api.telegram.org"
ANTHROPIC = "api.anthropic.com"

# Pytest exit codes that mean "the run itself broke", not "a test failed".
_NOT_A_TEST_FAILURE = {
    int(pytest.ExitCode.INTERRUPTED),
    int(pytest.ExitCode.INTERNAL_ERROR),
    int(pytest.ExitCode.USAGE_ERROR),
    int(pytest.ExitCode.NO_TESTS_COLLECTED),
}

# Only what the interpreter needs. No proxy variables, no tokens or keys from the outer shell.
_KEEP_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "VIRTUAL_ENV", "PYTHONPATH", "SYSTEMROOT", "TMPDIR")


def _run_probe(name: str, host: str, tmp_path: Path) -> tuple[int, str, Path]:
    marker = tmp_path / f"failsafe-{name}.txt"
    env = {k: os.environ[k] for k in _KEEP_ENV if k in os.environ}
    env["LADLE_B8_HOST"] = host
    env["LADLE_B8_FAILSAFE_MARKER"] = str(marker)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "pytest",
            f"{PROBE.as_posix()}::{name}",
            "-p",
            "no:cacheprovider",
            "-q",
            "--tb=short",
            "-rA",
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr, marker


@pytest.mark.parametrize(
    ("probe", "host"),
    [
        ("test_probe_socket", TELEGRAM),
        ("test_probe_urllib", TELEGRAM),
        ("test_probe_socket", ANTHROPIC),
        ("test_probe_urllib", ANTHROPIC),
        ("test_probe_swallowed", TELEGRAM),
        ("test_probe_swallowed", ANTHROPIC),
    ],
    ids=[
        "telegram-socket",
        "telegram-https",
        "anthropic-socket",
        "anthropic-https",
        "telegram-swallowed",
        "anthropic-swallowed",
    ],
)
def test_b8_network_call_fails_run_and_names_host(probe: str, host: str, tmp_path: Path) -> None:
    # Control: a test with no network call passes under the same configuration.
    code, out, marker = _run_probe("test_probe_clean", host, tmp_path)
    assert code == 0, f"B8: a test with no network call must pass, got exit {code}:\n{out}"
    assert not marker.exists()

    code, out, marker = _run_probe(probe, host, tmp_path)

    assert not marker.exists(), (
        f"B8: a call to {host} was not blocked by any no-network plugin "
        f"(the probe's failsafe had to stop it: {marker.read_text().split()}). Output:\n{out}"
    )
    assert code != 0, f"B8: a test that calls {host} must fail the run, but it exited 0:\n{out}"
    assert code not in _NOT_A_TEST_FAILURE, (
        f"B8: the run must fail as a test failure, not exit {code} (usage, collection or "
        f"internal error):\n{out}"
    )
    assert host in out, f"B8: the failed run must name the blocked host {host}. Output:\n{out}"

"""Unit tests for harness/no_network.py (H7). Synthetic hosts and values only."""

import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from harness import no_network

REPO = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(
    "host",
    [
        None,
        "",
        "localhost",
        "LOCALHOST.",
        "app.localhost",
        "127.0.0.1",
        "127.8.9.1",
        "::1",
        "[::1]",
        "0.0.0.0",  # noqa: S104
        "::",
        b"localhost",
        b"127.0.0.1",
    ],
)
def test_local_hosts_allowed(host: object) -> None:
    assert no_network.is_local_host(host)


@pytest.mark.parametrize(
    "host",
    [
        "api.telegram.org",
        "api.anthropic.com",
        "example.com",
        "10.0.0.1",
        "192.0.2.7",
        "2001:db8::1",
        b"example.com",
        42,
    ],
)
def test_remote_hosts_blocked(host: object) -> None:
    assert not no_network.is_local_host(host)


def test_loopback_connection_still_works() -> None:
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]

    def serve() -> None:
        conn, _ = server.accept()
        conn.sendall(b"ok")
        conn.close()

    thread = threading.Thread(target=serve)
    thread.start()
    with socket.create_connection(("localhost", port), timeout=5) as client:
        assert client.recv(2) == b"ok"
    thread.join(timeout=5)
    server.close()


def test_keys_and_proxies_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = {
        "HTTPS_PROXY": "http://proxy.invalid:1",
        "http_proxy": "http://proxy.invalid:1",
        "ANTHROPIC_API_KEY": "synthetic",
        "LADLE_TEST_ANTHROPIC_KEY": "synthetic",
        "TELEGRAM_BOT_TOKEN": "synthetic",
        "SOME_SECRET": "synthetic",
    }
    for name, value in fake.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LADLE_HARMLESS", "kept")
    removed = no_network._clear_environment()
    assert set(fake) <= set(removed)
    assert not set(fake) & set(os.environ)
    assert os.environ["LADLE_HARMLESS"] == "kept"


def _run_child(tmp_path: Path, source: str) -> tuple[int, str]:
    (tmp_path / "test_child.py").write_text(source)
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR") if k in os.environ}
    env["PYTHONPATH"] = str(REPO)
    proc = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "harness.no_network",
            "-p",
            "no:cacheprovider",
            "-q",
            "test_child.py",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return proc.returncode, proc.stdout + proc.stderr


def test_call_at_import_fails_run(tmp_path: Path) -> None:
    code, out = _run_child(
        tmp_path,
        "import socket\n"
        "try:\n    socket.getaddrinfo('blocked.example', 443)\nexcept OSError:\n    pass\n"
        "def test_ok():\n    pass\n",
    )
    assert code == 1, out
    assert "blocked.example" in out and "outside any test" in out


def test_call_in_fixture_fails_that_test_only(tmp_path: Path) -> None:
    code, out = _run_child(
        tmp_path,
        "import socket, pytest\n"
        "@pytest.fixture\ndef net():\n"
        "    try:\n        socket.gethostbyname('fixture.example')\n    except OSError:\n"
        "        pass\n"
        "def test_uses_net(net):\n    pass\n"
        "def test_clean():\n    pass\n",
    )
    assert code == 1, out
    assert "fixture.example" in out
    assert "1 passed" in out and "1 error" in out, out

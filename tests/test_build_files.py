"""Unit tests for the image's build inputs (F1, review round 1). Reads files only, no network.

The image installs only requirements.lock, with hashes and without resolving anything else, so
two builds of one commit ship the same code. These tests keep the lock, pyproject.toml and the
Dockerfile in step.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\\]+)")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _lock_entries() -> dict[str, tuple[str, int]]:
    """name -> (version, number of hashes) for every requirement in requirements.lock."""
    entries: dict[str, tuple[str, int]] = {}
    current: str | None = None
    for line in (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _PIN.match(line)
        if match is not None:
            current = _norm(match.group(1))
            assert current not in entries, f"{current} is listed twice"
            entries[current] = (match.group(2), 0)
        else:
            assert line.startswith(" "), f"unexpected line in requirements.lock: {line!r}"
        if current is not None and "--hash=sha256:" in line:
            version, count = entries[current]
            entries[current] = (version, count + line.count("--hash=sha256:"))
    return entries


def _pyproject_runtime_pins() -> dict[str, str]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pins: dict[str, str] = {}
    for dep in data["project"]["dependencies"]:
        match = _PIN.match(dep)
        assert match is not None, f"runtime dependency is not pinned with ==: {dep}"
        pins[_norm(match.group(1))] = match.group(2)
    return pins


def test_every_lock_entry_is_pinned_and_hashed() -> None:
    entries = _lock_entries()
    assert entries, "requirements.lock is empty"
    unhashed = sorted(name for name, (_, count) in entries.items() if count == 0)
    assert not unhashed, f"lock entries without a hash: {unhashed}"


def test_lock_matches_pyproject_runtime_pins() -> None:
    entries = _lock_entries()
    for name, version in _pyproject_runtime_pins().items():
        assert name in entries, f"{name} is in pyproject.toml but not in requirements.lock"
        assert entries[name][0] == version, (
            f"{name}: pyproject.toml pins {version}, requirements.lock has {entries[name][0]}"
        )


def test_lock_is_pure_generated_output() -> None:
    # The regenerate command (in requirements.in) writes the lock with --no-header, so any
    # hand-written line in the lock would be lost on the next regeneration.
    lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
    assert not [line for line in lock.splitlines() if line.lstrip().startswith("#")]
    header = (ROOT / "requirements.in").read_text(encoding="utf-8")
    assert "uv pip compile requirements.in --generate-hashes" in header
    assert "-o requirements.lock" in header


def test_requirements_in_matches_pyproject() -> None:
    lines = (ROOT / "requirements.in").read_text(encoding="utf-8").splitlines()
    pins = {}
    for line in lines:
        match = _PIN.match(line.strip())
        if match is not None:
            pins[_norm(match.group(1))] = match.group(2)
    assert pins == _pyproject_runtime_pins()


def test_dockerfile_installs_only_the_hashed_lock() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    installs = [line for line in dockerfile.splitlines() if "pip install" in line]
    assert installs == ["RUN pip install --require-hashes --no-deps -r requirements.lock"], (
        f"the image must install only the hashed lock, found {installs}"
    )
    assert re.search(r"^FROM \S+@sha256:[0-9a-f]{64}$", dockerfile, re.MULTILINE), (
        "base image must be pinned by digest"
    )


def test_dockerignore_sends_only_what_the_image_copies() -> None:
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    allowed = {line[1:] for line in lines if line.startswith("!")}
    assert "*" in lines
    assert allowed == {"requirements.lock", "app/", "migrations/"}

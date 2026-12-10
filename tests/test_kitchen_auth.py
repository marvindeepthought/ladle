"""Unit tests for app/kitchen_auth.py (K1, tech-design 9). Secrets are made at runtime."""

from __future__ import annotations

import secrets

import pytest

from app import kitchen_auth


@pytest.fixture
def secret(monkeypatch: pytest.MonkeyPatch) -> str:
    value = secrets.token_hex(32)
    monkeypatch.setenv(kitchen_auth.SECRET_ENV, value)
    return value


def test_pair_returns_cookie_that_checks(secret: str) -> None:
    cookie = kitchen_auth.pair(secret)
    assert cookie is not None
    assert cookie != secret
    assert kitchen_auth.cookie_ok(cookie)


@pytest.mark.parametrize("candidate", ["", "x", "ப" * 64, "\x00" * 64])
def test_pair_refuses_other_values(secret: str, candidate: str) -> None:
    assert kitchen_auth.pair(candidate) is None


def test_cookie_ok_refuses_missing_and_wrong(secret: str) -> None:
    assert not kitchen_auth.cookie_ok(None)
    assert not kitchen_auth.cookie_ok("")
    assert not kitchen_auth.cookie_ok(secret)
    assert not kitchen_auth.cookie_ok("ப")


def test_secret_is_read_on_every_call(secret: str, monkeypatch: pytest.MonkeyPatch) -> None:
    cookie = kitchen_auth.pair(secret)
    monkeypatch.setenv(kitchen_auth.SECRET_ENV, secrets.token_hex(32))
    assert not kitchen_auth.cookie_ok(cookie)


@pytest.mark.parametrize("value", [None, "", "a" * (kitchen_auth.MIN_SECRET_CHARS - 1)])
def test_short_or_missing_secret_pairs_nothing(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(kitchen_auth.SECRET_ENV, raising=False)
    else:
        monkeypatch.setenv(kitchen_auth.SECRET_ENV, value)
    assert kitchen_auth.pair(value or "") is None
    assert not kitchen_auth.cookie_ok("0" * 64)


def test_minimum_length_secret_pairs(monkeypatch: pytest.MonkeyPatch) -> None:
    value = "b" * kitchen_auth.MIN_SECRET_CHARS
    monkeypatch.setenv(kitchen_auth.SECRET_ENV, value)
    assert kitchen_auth.pair(value) is not None

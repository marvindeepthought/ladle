"""Kitchen pairing secret and cookie (issue K1, tech-design 9).

`KITCHEN_SECRET` (a Fly secret) is read on every call, never cached, so rotating it logs the
kitchen out at once. The cookie is an HMAC of a fixed label keyed with the secret: it holds
no secret, and a new secret makes every old cookie wrong.
"""

from __future__ import annotations

import hashlib
import hmac
import os

SECRET_ENV = "KITCHEN_SECRET"  # noqa: S105 (the variable's name, not a secret)
MIN_SECRET_CHARS = 32
COOKIE = "ladle_kitchen"
COOKIE_LABEL = b"ladle-kitchen-cookie-v1"
MAX_AGE_S = 400 * 24 * 60 * 60  # the longest cookie lifetime browsers keep


def _secret() -> str | None:
    """The secret, or None when unset or too short (then nothing can pair)."""
    value = os.environ.get(SECRET_ENV, "")
    return value if len(value) >= MIN_SECRET_CHARS else None


def _cookie_value(secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), COOKIE_LABEL, hashlib.sha256).hexdigest()


def pair(candidate: str) -> str | None:
    """The cookie value when `candidate` is the secret (constant-time compare), else None."""
    secret = _secret()
    if secret is None:
        return None
    if not hmac.compare_digest(candidate.encode("utf-8"), secret.encode("utf-8")):
        return None
    return _cookie_value(secret)


def cookie_ok(value: str | None) -> bool:
    """True when `value` is the kitchen cookie for the current secret."""
    secret = _secret()
    if secret is None or not value:
        return False
    return hmac.compare_digest(value.encode("utf-8"), _cookie_value(secret).encode("utf-8"))

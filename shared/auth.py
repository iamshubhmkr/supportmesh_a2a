"""Minimal per-department auth for cross-agent A2A calls.

An HS256 JWT signed with a shared secret, with the calling department in `sub`.
No managed IdP (out of scope) — just enough to demonstrate authenticated A2A.
Enforced ONLY when AUTH_SECRET is set, so local dev and tests run open by default.
"""
from __future__ import annotations

import time

import jwt

_ALGO = "HS256"


def make_token(subject: str, secret: str, ttl_seconds: int = 300) -> str:
    now = int(time.time())
    return jwt.encode(
        {"sub": subject, "iat": now, "exp": now + ttl_seconds}, secret, algorithm=_ALGO)


def verify_token(token: str, secret: str) -> dict:
    """Return the token claims, or raise jwt.InvalidTokenError if invalid/expired."""
    return jwt.decode(token, secret, algorithms=[_ALGO])

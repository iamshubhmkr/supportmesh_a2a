"""Per-department auth for cross-agent A2A calls: authentication AND authorization.

An HS256 JWT signed with a shared secret. Claims:
  sub   = the calling department (who asked)
  aud   = the department being called (a token minted for Billing is useless
          against Order — replaying a stolen token elsewhere fails)
  scope = the skills the caller may invoke on the callee (space-separated)

Authorization: each agent's card declares which callers may use which skills
(`ALLOWED_CALLERS`, e.g. "front_desk:*" or "audit:investigate_charges"). The
server checks `sub` against that policy and derives the granted scopes; a
caller outside the policy gets 403, not 401 — they're known, just not allowed.

No managed IdP (out of scope) — just enough to demonstrate authenticated AND
authorized A2A. Enforced ONLY when AUTH_SECRET is set, so local dev and tests
run open by default.
"""
from __future__ import annotations

import time

import jwt

_ALGO = "HS256"


def make_token(subject: str, secret: str, audience: str = "", scopes: list[str] | None = None,
               ttl_seconds: int = 300) -> str:
    now = int(time.time())
    claims: dict = {"sub": subject, "iat": now, "exp": now + ttl_seconds}
    if audience:
        claims["aud"] = audience
    if scopes:
        claims["scope"] = " ".join(scopes)
    return jwt.encode(claims, secret, algorithm=_ALGO)


def verify_token(token: str, secret: str, audience: str | None = None) -> dict:
    """Return the token claims, or raise jwt.InvalidTokenError if invalid/expired
    (or minted for another audience when `audience` is given)."""
    options = {"verify_aud": bool(audience)}
    return jwt.decode(token, secret, algorithms=[_ALGO], audience=audience or None,
                      options=options)


def parse_policy(spec: str) -> dict[str, set[str]]:
    """'front_desk:*,audit:investigate_charges' -> {caller: {skills}}."""
    policy: dict[str, set[str]] = {}
    for item in (p.strip() for p in (spec or "").split(",") if p.strip()):
        caller, _, skills = item.partition(":")
        policy.setdefault(caller.strip(), set()).update(
            s.strip() for s in (skills or "*").split() if s.strip())
    return policy


def granted_scopes(policy: dict[str, set[str]], caller: str, all_skills: list[str]) -> list[str] | None:
    """Skills `caller` may invoke, or None if the caller is not in the policy."""
    if not policy:
        return list(all_skills)  # no policy configured = every authenticated peer may call
    allowed = policy.get(caller)
    if allowed is None:
        return None
    return list(all_skills) if "*" in allowed else [s for s in all_skills if s in allowed]

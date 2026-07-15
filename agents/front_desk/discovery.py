"""Capability discovery for Front Desk.

Front Desk does NOT hard-code which agent does what. It reads each peer's Agent
Card (skills + tags) and routes by matching them to the customer's need. Adding a
department therefore needs ZERO Front Desk code: register its card (inproc) or add
its URL to EXTRA_PEERS (http), and it becomes discoverable + routable.

inproc mode: read the cards registered in the in-process peer registry.
http mode:   fetch /.well-known/agent-card.json from each configured peer URL.
"""
from __future__ import annotations

import time

from shared.config import get_settings


def _card_url(card) -> str:
    try:
        return card.supported_interfaces[0].url
    except Exception:
        return ""


def _index_inproc() -> dict[str, dict]:
    from shared.a2a_common import registered_cards

    index: dict[str, dict] = {}
    for name, c in registered_cards().items():
        tags = {t for sk in c.skills for t in sk.tags}
        index[name] = {"url": _card_url(c), "tags": tags, "skills": list(c.skills)}
    return index


def _index_http() -> dict[str, dict]:
    import httpx

    index: dict[str, dict] = {}
    for name, url in get_settings().peer_endpoints().items():
        try:
            data = httpx.get(f"{url}/.well-known/agent-card.json", timeout=5.0).json()
            tags = {t for sk in data.get("skills", []) for t in sk.get("tags", [])}
            index[name] = {"url": url, "tags": tags, "skills": data.get("skills", [])}
        except Exception:
            continue  # a peer that's down is simply not routable this turn
    return index


_INDEX: dict[str, dict] | None = None
_INDEX_AT: float = 0.0


def peer_index(refresh: bool = False) -> dict[str, dict]:
    """{name: {"url", "tags": set, "skills": [...]}} discovered from live cards.

    Cards are re-fetched after DISCOVERY_TTL_SECONDS (default 30s) so a peer that
    was down at startup — or a department added to EXTRA_PEERS later — becomes
    routable without restarting Front Desk. 0 = cache forever."""
    global _INDEX, _INDEX_AT
    s = get_settings()
    ttl = s.discovery_ttl_seconds
    stale = ttl > 0 and (time.monotonic() - _INDEX_AT) > ttl
    if _INDEX is None or refresh or stale:
        _INDEX = _index_http() if s.a2a_mode == "http" else _index_inproc()
        _INDEX_AT = time.monotonic()
    return _INDEX


def capability_catalog() -> dict[str, list[str]]:
    """name -> sorted capability tags, for feeding the router."""
    return {name: sorted(meta["tags"]) for name, meta in peer_index().items()}

"""Capability discovery for Front Desk.

Front Desk does NOT hard-code which agent does what. It reads each peer's Agent
Card (skills + tags) and matches them to the customer's need. Adding a fifth
department therefore requires zero Front Desk code changes — just a reachable
card. (Demo this in interviews.)

inproc mode: build cards directly from the peer modules.
http mode:   fetch /.well-known/agent-card.json from each peer URL.
"""
from __future__ import annotations

from shared.config import get_settings

# tag -> department, used to map card skills to routable peers
def _card_index() -> dict[str, dict]:
    """Return {peer_name: {"tags": set(...), "skills": [...]}} from live cards."""
    s = get_settings()
    index: dict[str, dict] = {}

    if s.a2a_mode == "http":
        import httpx
        for name, url in (("billing", s.billing_url), ("order", s.order_url),
                          ("knowledge", s.knowledge_url)):
            try:
                r = httpx.get(f"{url}/.well-known/agent-card.json", timeout=5.0)
                data = r.json()
                tags = {t for sk in data.get("skills", []) for t in sk.get("tags", [])}
                index[name] = {"tags": tags, "skills": data.get("skills", [])}
            except Exception:
                continue
        return index

    # inproc: import the card builders
    from agents.billing.card import card as billing_card
    from agents.order.card import card as order_card
    from agents.knowledge.card import card as knowledge_card
    for name, c in (("billing", billing_card()), ("order", order_card()),
                    ("knowledge", knowledge_card())):
        tags = {t for sk in c.skills for t in sk.tags}
        index[name] = {"tags": tags, "skills": list(c.skills)}
    return index


_INDEX: dict[str, dict] | None = None


def peer_tags() -> dict[str, set]:
    global _INDEX
    if _INDEX is None:
        _INDEX = _card_index()
    return {name: meta["tags"] for name, meta in _INDEX.items()}
